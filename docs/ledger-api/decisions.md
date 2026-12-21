# Decisions taken in ledger-api 1.0

The build plan (LEX-3585, revision 4, with revision 3's promises and hard parts) fixed what the contract must
guarantee. Where it left a choice open, 1.0 takes the simplest reading below. Each can be revisited by a `1.x`
addition or, where it would break a reader, by `2`.

1. **Transport.** `POST {rest_base}/{call}` with an `{ok, result}` / `{ok: false, code, error}` envelope, the shape
   Lexi's Ledger already serves for its native calls, so the first implementation adds routes, not a new style.
   Discovery is unauthenticated; everything else takes one Bearer credential.
2. **Roles on credentials.** `owner`, `agent`, `answer_authority`, `dispatcher` (plus read-only). Issuing credentials
   stays the implementation's business; `whoami` makes the result checkable.
3. **No `answer` for owners.** An owner's answers always go through an answer authority (Forge for the app, voice for
   calls), so every acceptance carries a signed statement. Owners keep the protected steps (close, edge removal,
   revise, withdraw).
4. **Ed25519 and RFC 8785.** One signature scheme, one canonical form (floats excluded, none are carried). The
   statement carries no expiry: the request id and the ask revision answer replay, and no clock is trusted.
5. **Answers as option-id sets plus optional text.** `select: one | many` and `text: none | optional | required`
   cover today's single, multi-select and free-text items; options are signed sorted.
6. **One ask per item, immutable owner.** Re-asking is a new revision of the same ask; a withdrawn ask is final (a new
   question is a new item).
7. **Conditional edges.** A dependency on any item that carries an ask must be conditional; a met edge is never
   recalled; a blocked edge (withdrawn, or rejected) is cleared only by the owner or an authority removing it; a new
   revision turns a blocked edge back to pending. Protection covers **both ends** of a conditional edge and items with
   an open ask, whatever the ask's state.
8. **Edges only by `edge_add`.** `item_create` takes no dependencies, so "conditional at capture too" is one rule in
   one call.
9. **Defaults permitted per revision.** `default_permit` is an authority call recorded from an owner act; a revision
   resets it. Agent-wide default permission is left out of 1.0.
10. **Delivery states.** `pending → sent → claimed → done | failed | declined`, with `unknown` and `released` for the
    dispatcher's reconciliation and `superseded` for re-asks. A claim may be taken before the dispatcher records the
    send. Settled receipts are never superseded.
11. **Views.** `needs_review` is delivery-based (an answered ask whose current receipt ended `failed` or `declined`,
    or is `unknown`); it needs no review flag of its own. Agents and authorities may read any owner of their tenant;
    owners only themselves.
12. **Feed.** One ordered feed per tenant with a `generation` that changes on restore (Lexi's Ledger already has one).
13. **Evidence.** Copies inline as base64 in 1.0 (bounded by `max_evidence_bytes`); pointers only for schemes the
    Ledger declares durable. No separate upload call.
14. **Limits in discovery.** `max_options` at least 8 (today's Forge items carry up to 8 options), at most 16.
15. **Errors.** One flat code table; refusals carry the current ask (`ask_stale`, `ask_answered`, `ask_closed`) so a
    client can redraw without another read.
16. **Not in 1.0:** adoption of orphaned asks (declared capability `adoption`, not tested), agent-wide defaults,
    multiple tenants per credential, uploads, MCP transport details beyond the tool list.
17. **The suite needs five credentials and one owner name** (owner, two agents, an authority with its signing key, a
    dispatcher; `other_owner`). A Ledger's test instance provisions them; the suite never needs the Ledger's own
    secrets.
