# Decisions taken in ledger-api 1.0

The build plan (LEX-3585, revision 4, with revision 3's promises and hard parts) fixed what the contract must
guarantee. Where it left a choice open, 1.0 takes the simplest reading below. Each can be revisited by a `1.x`
addition or, where it would break a reader, by `2`.

1. **Transport.** `POST {rest_base}/{call}` with an `{ok, result}` / `{ok: false, code, error}` envelope, the shape
   Lexi's Ledger already serves for its native calls, so the first implementation adds routes, not a new style.
   Discovery is unauthenticated; everything else takes one Bearer credential.
2. **Roles on credentials.** `owner`, `steward`, `agent`, `answer_authority`, `dispatcher` (plus read-only). Issuing credentials
   stays the implementation's business; `whoami` makes the result checkable.
3. **No `answer` for people.** A decider's answers always go through an answer authority (Forge for the app, voice for
   calls), so every acceptance carries a signed statement. Deciders keep the protected steps (close, edge removal,
   revise, withdraw).
4. **Ed25519 and RFC 8785.** One signature scheme, one canonical form (floats excluded, none are carried). The
   statement carries no expiry: the request id and the ask revision answer replay, and no clock is trusted.
5. **Answers as option-id sets plus optional text.** `select: one | many` and `text: none | optional | required`
   cover today's single, multi-select and free-text items; options are signed sorted.
6. **One ask per item, immutable decider.** Re-asking is a new revision of the same ask; a withdrawn ask is final (a new
   question is a new item).
7. **Conditional edges.** A dependency on any item that carries an ask must be conditional (32 adds decisions and
   approvals without one); a met edge is never recalled; an edge blocked by a withdrawal is cleared only by its decider or an authority
   removing it; one blocked by a rejection also returns to pending when the decider or an authority revises the ask.
   Removing the edge is protected whatever the ask's state; closing follows decision 31.
8. **Edges only by `edge_add`.** `item_create` takes no dependencies, so "conditional at capture too" is one rule in
   one call.
9. **Defaults permitted per revision.** `default_permit` is an authority call recorded from an act of the decider; a revision
   resets it. Agent-wide default permission is left out of 1.0.
10. **Delivery states.** `pending → sent → claimed → done | failed | declined`, with `unknown` and `released` for the
    dispatcher's reconciliation and `superseded` for re-asks. A claim may be taken before the dispatcher records the
    send. Settled receipts are never superseded.
11. **Views.** `needs_followup` is delivery-based (an answered ask whose current receipt ended `failed` or `declined`,
    or is `unknown`); it needs no review flag of its own. It goes by decider, like `awaiting_decider`;
    `ready` and `waiting` go by item owner and split that owner's open items. Only a person who is no steward is held to
    their own views.
12. **Feed.** One ordered feed per tenant with a `generation` that changes on restore (Lexi's Ledger already has one).
13. **Evidence.** Copies inline as base64 in 1.0 (bounded by `max_evidence_bytes`); pointers only for schemes the
    Ledger declares durable. No separate upload call.
14. **Limits in discovery.** `max_options` at least 8 (today's Forge items carry up to 8 options), at most 16.
15. **Errors.** One flat code table; `ask_stale` and `ask_answered` carry the current ask (`ask_closed` may) so a
    client can redraw without another read.
16. **Not in 1.0:** adoption of orphaned asks (declared capability `adoption`, not tested), agent-wide defaults,
    multiple tenants per credential, uploads, receipt causes other than `answer`, redaction (a call that replaces a protected title with a fixed
    neutral text is planned for 1.x), MCP transport details beyond the tool list.
17. **Consequences bound to the revision.** The digest covers the item title and the conditional dependents; while an
    ask is open, changing either writes a new revision. Options a pending dependent names keep their meaning across
    revisions (`option_in_use`). Only the decider or an authority reopens an answered ask.
18. **Permissions bound to terms.** `default_permit` names the revision and digest the decider saw.
19. **Request ids bound to their call; retried claims re-checked.** A replay never authorises acting on a claim that
    is no longer held.
20. **Sessions.** A claim's session is checked against the credential when the credential is bound to a session;
    otherwise it is the caller's own name for it. Lexi binds agent credentials to sessions through Forge.
21. **Every path.** The safeguards bind an implementation's native calls too; the suite tests `ledger-api/1` only.
22. **Forge's start check without pytest** (`niuu.ledger_api.startcheck`); pytest is needed only for the full suite.
23. **Work hung on an answer.** After an acceptance, only the decider or an authority may add a conditional edge
    onto the ask: an answer never releases work the decider was not shown. Agents file follow-up work as new items.
    For the same reason only they change the title of work that depends on an answered ask, or of an answered
    `approval`; bodies stay free, and so do the titles of answered items of other kinds.
24. **Incomplete is not conformant.** A run with skipped checks exits 6, not 0.
25. **Outputs read leniently, codes by status.** A 1.0 reader accepts output members and enum values it does not know,
    and judges an unknown error code by its HTTP status. The suite is stricter with a Ledger that declares `1.0`
    itself: only the contract adds values, never an implementation. Timestamps are checked as RFC 3339 by niuu itself.
26. **Room for 1.x, settled before anyone built 1.0.** The digest covers every term, known or not; a credential may
    see less than its tenant; a Ledger may protect more writes than 1.0 lists if discovery says which calls; events
    and receipts may be about something else than an item; `needs_followup` names the delivery view, so `needs_review`
    stays free.
27. **Owner and decider are two people's jobs.** An item belongs to whoever is responsible for it, a person, an agent or a
    session, and agents file work for each other. An ask has its own decider, always a person, and every protected step
    follows the decider: handing an item over never moves a say. An agent may still put an ask to a more lenient person;
    the card and the digest show who. This replaced "an item's owner is the person the work is for" before 1.0 was built.
28. **`steward`.** A person who steers every item of the tenant without deciding other people's asks. `owner` stays narrow
    (a person on their own items): 1.x may widen it, not narrow it.
29. **A reason for every item.** Whoever creates an item says in one line why, or `"n/a"`. Asking for it later would refuse
    input that 1.0 accepted, so it is required from the start.
30. **A complete run needs seven credentials and one more person's name** (owner, steward, two agents, an authority with
    its signing key, a dispatcher, a read-only one; `other_owner`), and a pointer target when the Ledger keeps pointers. A Ledger's
    test instance provisions them; the suite never needs the Ledger's own secrets.
31. **An answer settles the work.** Closing is protected while an ask concerned is open, on both ends. Afterwards `dropped`
    is free, and `done` too where every condition is `met`: a yes needs no second yes to be ticked off, and a no can't be
    reported as done. Released work keeps its title, also through a revision or a withdrawal, and an earlier yes never
    releases work added later: otherwise a yes could be spent on other work. This replaced "closing either end is protected whatever the ask's state", which sent every approved
    piece of work back to the decider.
32. **A decision never frees work by being closed.** Without an ask, a plain edge onto a `decision` or an `approval` was
    met by `done`, whatever had been decided: a no could start the work. Now only an answer that chose one of the
    options the edge names does, so the ask comes first. This refuses a call that 1.0 took before, and an edge from
    before is no longer met by `done`: an exception to "`1.x` only adds" ([versioning.md](versioning.md)): it was
    settled before any Ledger accepted answers through 1.0, and the forms of calls and answers are the same.
33. **The Ledger says how many taps an answer takes.** Doors and apps each worked it out from what they knew of an item, and
    could differ. One optional field, `needs_confirmation`, and leaving it out means the careful answer, so a Ledger
    without it and a client that doesn't know it both stay right.
34. **Work carries no question of its own.** A task with an ask came back into `ready` after any answer, so after a no
    somebody could start it. Letting an option say that it releases the item it is asked on would be a second way to say
    what a conditional edge says already, and every client would need to know both. So the question is an item of its own,
    and the work waits for the options that free it. This refuses a call that 1.0 took before, the second exception to
    "`1.x` only adds" ([versioning.md](versioning.md)), settled like decision 32 before any Ledger accepted answers.
