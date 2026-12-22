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
   recalled; an edge blocked by a withdrawal is cleared only by the owner or an authority removing it; one blocked by
   a rejection also returns to pending when the owner or an authority revises the ask. Protection covers **both ends**
   of a conditional edge and items with an open ask, whatever the ask's state.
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
17. **Consequences bound to the revision.** The digest covers the item title and the conditional dependents; while an
    ask is open, changing either writes a new revision. Options a pending dependent names keep their meaning across
    revisions (`option_in_use`). Only the owner or an authority reopens an answered ask.
18. **Permissions bound to terms.** `default_permit` names the revision and digest the owner saw.
19. **Request ids bound to their call; retried claims re-checked.** A replay never authorises acting on a claim that
    is no longer held.
20. **Sessions.** A claim's session is checked against the credential when the credential is bound to a session;
    otherwise it is the caller's own name for it. Lexi binds agent credentials to sessions through Forge.
21. **Every path.** The safeguards bind an implementation's native calls too; the suite tests `ledger-api/1` only.
22. **Forge's start check without pytest** (`niuu.ledger_api.startcheck`); pytest is needed only for the full suite.
23. **Work hung on an answer.** After an acceptance, only the owner or an authority may add a conditional edge onto
    the ask: the owner's answer never releases work the owner was not shown. Agents file follow-up work as new items.
24. **Incomplete is not conformant.** A run with skipped checks exits 6, not 0.
25. **Outputs read leniently, codes by status.** A 1.0 reader accepts output members and enum values it does not
    know, and judges an unknown error code by its HTTP status. Timestamps are checked as RFC 3339 by niuu itself.
26. **The suite needs five credentials and one owner name** (owner, two agents, an authority with its signing key, a
    dispatcher; `other_owner`). A Ledger's test instance provisions them; the suite never needs the Ledger's own
    secrets.
