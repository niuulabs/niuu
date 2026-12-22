# Answer authorities and the signed answer statement

Only an ask's **decider** answers it: a person, whoever owns the item. The decider never calls the Ledger to answer;
an **answer authority** does it for them, after proving to itself that the decider acted, and signs a statement saying
so. The Ledger accepts an answer only from a listed authority, only with a valid signature, and only for the exact
terms the statement names.

## The authority model

- An **answer authority** is a principal with the `answer_authority` role, its own credential and its own **Ed25519
  key pair**. The Ledger's configuration lists each authority: principal, tenant(s), public key. The private key never
  leaves the authority.
- In niuu, **Forge** is an answer authority: it signs only for an authenticated, tenant-scoped credential of the decider (the
  person signed in on the app), and only for the ask revision and digest its card was bound to on the server. A
  **voice** service is its own authority: it signs only for a credential-backed live call with a confirming turn bound
  to the exact offer read out. Each signs as itself; neither signs for the other.
- **Agents are never answer authorities.** An agent credential calling `answer` is `not_answer_authority`, whatever it
  signs. Agents cannot record an answer by any other call either: they cannot close an item carrying an open ask,
  remove a conditional edge, or close the work behind one as done before the ask permits it.
- Revoking an authority is a configuration change in the Ledger: remove it or rotate its key. Acceptances it signed
  stay valid history.
- The Ledger keeps every accepted statement and its signature with the acceptance. They are the record that the decider
  acted, checkable later by anyone holding the authority's public key.

## The statement

```json
{
  "v": 1,
  "authority": "authority:forge",
  "decider": "person:alex",
  "tenant": "home",
  "item_id": "I-123",
  "ask_id": "A-77",
  "ask_revision": 2,
  "digest": "sha256:…",
  "answer": {"options": ["approve"], "text": "Ship it after the train."},
  "basis": "explicit",
  "request_id": "app:3f2a…",
  "signed_at": "2026-12-21T12:00:00Z"
}
```

- `answer` is the **complete** answer: the chosen option ids, **sorted** ascending (by code point) with no repeats
  (unsorted is `statement_invalid`), and the free text if any. Nothing the decider chose is outside the signature.
- `basis` is `explicit` (the decider chose) or `default` (a permitted default fell due; signed by the authority that runs
  the timer).
- `request_id` is the id the authority uses for this answer at the Ledger; the `answer` call's `request_id` must equal
  it. Retrying an answer whose outcome is unknown re-sends the **same** statement and signature.
- `signed_at` is informational. The Ledger does not reject a statement for its age: replay is answered by the request
  id (the same id replays the stored acceptance) and by the ask (a statement for an old revision or digest is
  `ask_stale`; a second answer to one revision is `ask_answered`).

### Signature

`signature = base64url_nopad(Ed25519_sign(private_key, canonical(statement)))` — exactly 86 characters of the
base64url alphabet. Decoding is strict: a signature whose characters are not the canonical encoding of its 64 bytes
(spare bits set, padding, extra characters) does not verify.

Known-answer vectors (a fixed seed, statement, canonical text and signature; an ask, its digest input and digest) are
in [`contracts/ledger-api/v1/vectors.json`](../../contracts/ledger-api/v1/vectors.json). Every implementation, in any
language, must reproduce them exactly.

### Canonical JSON

The bytes signed, digested and compared are the JSON text produced by RFC 8785 (JSON Canonicalization Scheme), applied
to values that contain **no floating-point numbers** (the contract carries none in these objects) and only integers
with an absolute value of at most 2^53 − 1, written in decimal without exponent. Strings must be well-formed Unicode
(a lone surrogate has no canonical form):

- object members sorted by their names' UTF-16 code units; no whitespace;
- strings with only the escapes JSON requires: `\"`, `\\`, `\b`, `\f`, `\n`, `\r`, `\t`, and `\u00XX` (lowercase hex)
  for the other control characters; every other character as UTF-8;
- `true`, `false`, `null` as written; arrays in their order.

`niuu.ledger_api.canonical` implements it (`canonical_bytes`, `terms_digest`) and `niuu.ledger_api.statement` signs
and verifies (`sign_statement`, `verify_statement`).

## What the Ledger checks

In the order given in [the answer rules](README.md#answers): authority and caller; request id match, signature and
sorted options; the ask and the identity fields; request-id replay and withdrawal; revision and digest; one acceptance
per revision; Ready; the answer's fit; and for defaults permission, due time and the exact default option — from the
withdrawal check on, inside one transaction serialised per ask.

## Defaults

`default_permit {ask_id, ask_revision, digest, permitted}` is also an authority call: the decider's permission to let
that revision's default apply, recorded only from an act of the decider the authority verified (an explicit setting in the app,
for example) and bound to the revision and digest the decider saw: a permission for terms that are no longer current is
`ask_stale` and permits nothing. A new revision resets it. Agents cannot permit defaults.
