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
2. **An ask** on an item, at most one per item: an immutable **owner** (the person who answers), options with stable
   ids, at most one recommended, each option's **next step**, the **asking agent** (from its credential, never from
   input), the **recipient**, an optional **default** with terms, an **ask revision** and a **terms digest**.
3. **Answers** only from an **answer authority**, as a **signed statement** covering owner, tenant, item, ask, ask
   revision, digest, the complete answer (options and any free text), its basis (explicit or default) and request id.
   Accepted only while the ask is open, current and **Ready**; **one acceptance per ask revision**, transactionally; the
   acceptance and its delivery obligation are written together.
4. **Dependencies on the accepted option**: a hard dependency on an item that carries an ask is a **conditional edge**;
   it is released only by an accepted answer that chose a permitting option.
5. **Delivery** obligations with receipts, an exclusive **recipient claim**, an explicit outcome and reconciliation.
6. **Owner-scoped neutral views**: `ready`, `needs_review`, `waiting`, `awaiting_owner`.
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
  Every call may also answer `rate_limited`, `internal` or `unavailable`.
- MCP: when discovery names an MCP endpoint, the calls marked `mcp` in
  [calls.json](../../contracts/ledger-api/v1/calls.json) are its tools, named `ledger_{call}`, with the same inputs and
  results ([mcp-tools.json](../../contracts/ledger-api/v1/mcp-tools.json)). `answer`, `default_permit` and
  `delivery_record` are never MCP tools: agents never answer, permit defaults or record deliveries.
- Inputs are closed: an unknown field is `validation_failed`. Outputs may gain fields in `1.x`; readers ignore fields
  they do not know.

## Who calls: credentials and roles

How credentials are issued is the implementation's business (discovery's `sign_in.docs` says where). Each credential
resolves to one **principal** (`namespace:name`, e.g. `person:alex`, `agent:steve`, `authority:forge`), one **tenant**
and one or more **roles**; `whoami` shows them. A credential may be read-only: any write is then `forbidden`.

| Role | May |
|---|---|
| `agent` | create and update items, add edges, open, revise and withdraw its own asks, claim and acknowledge receipts addressed to it, read |
| `owner` | everything an agent may, on items it owns, plus the protected steps: close protected items, remove conditional edges, withdraw or revise any ask it owns. An owner does **not** call `answer`: its answers reach the Ledger through an answer authority |
| `answer_authority` | `answer`, `default_permit`, and the protected steps on behalf of the owner (close, edge removal, revise, withdraw) |
| `dispatcher` | `delivery_record`, `delivery_list` for every recipient |

All reads are tenant-scoped: an id from another tenant is `not_found`.

## Writes, request ids and unknown outcomes

Every write carries a `request_id`, scoped to the calling principal. The Ledger stores each write's result with its
request id, in the same transaction as the write:

- the same request id with the same body returns the stored result with `replayed: true`, whatever has happened since;
- the same request id with a different body is `request_id_reused`;
- a refused write stores nothing: the same request id may be sent again once the cause is gone;
- when a write's outcome is unknown (a timeout, a lost response, `internal`, `unavailable`), the caller retries with
  the **same** request id and the same body, and nothing else, until it gets an answer. It never makes a different
  choice for the same thing before the first is reconciled.

Bodies are compared by their canonical form ([answer-authority.md](answer-authority.md#canonical-json)), so key order
and whitespace do not matter.

## Items

An item has a tenant, an owner, a kind, a title, an optional body, a state (`open`, `done`, `dropped`), an **item
revision** (bumped by any change to it) and its producer (`principal` and `key`). The core kinds are `task`,
`decision`, `approval` and `waiting`; discovery lists any others. An implementation may keep more on an item (its own
layer); nothing here requires it.

**Ready**: an item is Ready when it is open and every one of its dependencies is met.

`item_close` closes an item `done` or `dropped`. It is **protected** — only the owner or an answer authority — when the
item carries an open ask, or is either end of a conditional edge, **whatever the state of that edge's ask** (open,
answered, withdrawn). A protected step by an agent is `protected`.

## Edges

`edge_add {from, to}`: `from` depends on `to`. A plain edge is met when `to` is `done`.

A **conditional edge** carries `condition {ask_id, options}`, where `ask_id` is the ask on `to` and `options` are
option ids of that ask (`validation_failed` otherwise). Adding an edge that exists with the same condition returns it;
with another condition it is `validation_failed`. Its state:

- `pending` until the ask has an acceptance;
- `met` when an acceptance chose at least one of `options`. A met edge stays met: a later revision of the ask does not
  recall released work;
- `blocked` when the ask was withdrawn, or the latest acceptance chose none of `options`. A blocked edge stays blocked
  until the owner or an answer authority removes it. Closing `to` never releases it.

A conditional edge's state follows the **latest acceptance** of its ask while it is not yet met: an ask revised after
a rejecting answer turns the edge back to `pending`.

Rules that keep agents from answering for the owner by other means:

- a dependency on an item that carries an ask (open, answered or withdrawn) **must** be conditional: a plain
  `edge_add` onto it is `conditional_edge_required`;
- `ask_open` on an item that already has plain dependents (from open items) is `conditional_edge_required`;
- removing a conditional edge is protected, whatever the ask's state;
- closing either end of a conditional edge is protected, whatever the ask's state;
- an edge that would close a cycle is `dependency_cycle`.

Closing an item that carries an open ask (by the owner or an authority) leaves the ask as it is; it can no longer be
answered because the item is not Ready, and its conditional edges stay pending.

## Asks

`ask_open {item_id, terms, evidence?}` opens the item's one ask at revision 1. The terms
([`AskTerms`](../../contracts/ledger-api/v1/schemas/ledger-api.schema.json)):

- `question`; `options` (0–16, stable ids unique in the ask, labels unique, at most one `recommended`, each with its
  `next_step`); `select` `one` or `many`; `text` `none`, `optional` or `required` — **free text only where declared**;
  an ask with no options must have `text: required`;
- `recipient` (absent: the asking agent);
- `default {option, after | at, terms}` (optional): the option an unanswered ask resolves to and when. `after` counts
  from the revision's `revised_at`; the ask shows `default_due_at`;
- `needed_by` (optional).

The **owner** is the item's owner, fixed for the ask's life. The **asking agent** is the principal of the credential
that opened it. Evidence cited is kept before the ask exists; if any cannot be kept, nothing is written
(`evidence_not_kept`).

`ask_revise {ask_id, if_revision, terms}` (asking agent, owner or answer authority) writes revision `n+1` with a new
digest. `if_revision` must be the current revision (`ask_stale` otherwise). An `answered` ask goes back to `open` (this
is how the owner changes their mind); its acceptances stay in history; work already released is not recalled; every
outstanding receipt of earlier revisions (`pending`, `sent`, `unknown`, `claimed`) becomes `superseded` **in the same
commit**, and later claims or acknowledgements on them are refused (`receipt_superseded`). The default permission is
reset: the owner permits defaults per revision.

`ask_withdraw` (asking agent, owner or answer authority) ends an open ask: later answers are `ask_closed`, and its
conditional edges become `blocked`. A withdrawn ask cannot be revised or reopened. An answered ask cannot be withdrawn
(`ask_answered`); revise it instead.

### The terms digest

`digest = "sha256:" + hex(sha256(canonical(T)))` where `T` is the object

```
{ "item_id", "ask_id", "revision", "owner", "tenant", "asking_agent", "recipient",
  "question", "options", "select", "text", "default"?, "needed_by"?, "evidence": [evidence_id, …] }
```

with `options` in the ask's order, each option exactly as stored (absent fields absent), `recipient` resolved, and
`evidence` the kept evidence ids in citation order. Canonical JSON is defined in
[answer-authority.md](answer-authority.md#canonical-json). Anyone holding the ask can recompute its digest, so a client
can prove which terms the owner saw.

## Answers

`answer {request_id, statement, signature}` is the only way an ask is answered. The statement and its signature are
defined in [answer-authority.md](answer-authority.md). The Ledger checks, in this order, and refuses with the first
failing code:

1. the caller is an answer authority whose principal is `statement.authority` — `not_answer_authority`;
2. `request_id == statement.request_id`, the signature verifies with that authority's key, and the statement's
   `tenant`, `owner` and `item_id` are the ask's — `statement_invalid`;
3. the request id: a stored result for it replays; another body is `request_id_reused`;
4. the ask exists in the tenant — `not_found`; it is not withdrawn — `ask_closed`;
5. `ask_revision` and `digest` are the current ones — `ask_stale` (with `current`);
6. the current revision has no acceptance — `ask_answered` (with the first acceptance, which stands);
7. the item is Ready — `ask_not_ready`;
8. the answer fits the terms — `answer_invalid`: every option id is one of the ask's; `select: one` takes exactly one
   option, or none when the ask has no options; `select: many` takes one or more, or none only when the ask has no
   options; `text` is absent when `none`, present when `required`;
9. for `basis: default`: the revision's default is permitted (`default_not_permitted`), due (`default_not_due`) and the
   answer is exactly `{options: [default.option]}` (`default_mismatch`).

Steps 4 to 9 and the write happen in **one transaction, serialised per ask** with every other answer, revision and
withdrawal of that ask: of any number of concurrent answers to one revision, exactly one is accepted. The write records
the **acceptance** (with the statement and signature, kept as evidence of the owner's act), the **delivery obligation**
(a receipt in state `pending` for the recipient), the ask's state `answered`, the conditional edges' new states, and
feed events, together.

Answer **options are compared as a set** (order does not matter in the signed answer: signers sort them).

### Defaults and timers

A default is applied only by an answer authority (in niuu, Forge's timer) through `answer` with `basis: default`, and
only when the owner has permitted it with `default_permit` (sent by an answer authority from the owner's act). The
Ledger re-checks permission, due time, the current revision's default option and the ask's state in the same
serialised transaction, so a timer racing an explicit answer, a revision or a withdrawal either wins whole or is
refused. A timer for an earlier revision is `ask_stale`. Without permission the ask simply waits.

## Delivery

Each acceptance writes one receipt for the recipient. Its states:

```
pending ─sent→ sent ─claim→ claimed ─ack→ done | failed | declined
   │             │ unknown ↗ (reconcile) ─released→ sent
   └─────────────┴──── a new ask revision ───→ superseded
```

- The **dispatcher** (in niuu, Forge) records `sent` when it has handed the answer to the recipient's session, with the
  receipt id as the message's request id; `unknown` when it cannot tell; `released` to free a claim it has reconciled
  as abandoned (claimed or unknown back to `sent`). It never resends blind: an `unknown` receipt is reconciled first.
- The **recipient** claims a receipt for one session (`delivery_claim {receipt_id, session}`) before acting. Only the
  recipient principal may claim (`forbidden`); a second session is `receipt_claimed` until the dispatcher releases;
  the same session claiming again succeeds and changes nothing. The claim's answer carries the acceptance, so the
  recipient acts on exactly what was accepted. A claim may be taken from `pending`, `sent` or `unknown` (the answer may
  arrive before the dispatcher records it).
- The claiming session acknowledges its explicit outcome (`delivery_ack`): `done`, `failed` or `declined`. Another
  session is `receipt_claimed`; no claim is `receipt_state`; a settled receipt takes no second outcome
  (`receipt_state`) and is not superseded by a later revision.
- `delivery_list`: the dispatcher, answer authorities and owners see every receipt of the tenant (owners: of their
  items); an agent sees only receipts addressed to it.

The promise is "one answer, delivery tracked and reconciled", not "acted on exactly once".

## Views

`view {name, owner}` returns open items of one owner. Owners may read only their own views (`forbidden`); other roles
read any owner in their tenant.

| View | Items |
|---|---|
| `ready` | carrying an open ask, Ready: the only rows a client shows answer buttons on |
| `waiting` | carrying an open ask that is not Ready, and items of kind `waiting` |
| `needs_review` | carrying an answered ask whose current receipt ended `failed` or `declined`, or is `unknown` |
| `awaiting_owner` | carrying an open ask, Ready or not (what a voice client reads out) |

Order: `needed_by` (absent last), then creation, then id. Pages: `limit` (at most discovery's `max_page`) and `after`
(an opaque cursor from `next`). A cursor the Ledger did not issue is `validation_failed` (or `cursor_expired`),
never an unfiltered read.

## Feed

`feed {after?, limit?}` returns the tenant's changes in commit order: each event has a `seq` strictly increasing within
one `generation`, a type, the item and, where it applies, the ask, revision and receipt. Every committed change appears
exactly once after any cursor that precedes it. `next` is returned on every page, empty or not. When the Ledger is
restored its generation changes and an older cursor is `cursor_expired`: the reader reads its views again and follows
the feed from a fresh start.

## Evidence

Evidence is cited on `item_create`, `ask_open` and `ask_revise`:

- `copy {media_type, content_base64, name?}`: the Ledger keeps the bytes; `evidence_get` returns them;
- `pointer {uri, version, sha256, name?}`: a durable private pointer pinned to one version; kept only if its URI scheme
  is in discovery's `evidence.pointer_schemes`.

A copy larger than `max_evidence_bytes`, or a pointer with another scheme, is `evidence_not_kept` and nothing is
written. Kept evidence is never changed or deleted while an item or acceptance cites it.

## What is not in the contract

The personal layer of an implementation (objectives, projects, habits, privacy areas, briefs) and every native call it
offers besides these. Forge never needs them. How an implementation stores, backs up or restores its data, except that
a restore changes the feed's generation.
