# The conformance suite

A service is a Ledger when it passes `niuu ledger conformance` on a test instance. The suite is black box: it talks
to the Ledger only through the calls of `ledger-api/1`, and it checks every answer against the contract's schemas and
error table as well as the behaviour each check names. Every id it writes carries a per-run tag, so it can run again
and again against one instance. **Never run it against a live Ledger:** it writes items, asks and answers.

```bash
niuu ledger conformance --url https://ledger-test.example:8443 --token-file ./conformance.toml \
    [--read-only] [--report report.json] [--timeout 30] [--concurrency 8] \
    [--max-send-bytes 16777216] [-k EXPRESSION]
```

The exit code is 0 only when every check passed; 1 when a check failed; **6 when none failed but some were skipped**
(an optional credential or fixture was missing, a body was above `--max-send-bytes`, or the Ledger declares
`protects.{call}` and refused the very write a check needed; any other failure of that check stays a failure): such a run is incomplete and
proves no conformance. `--report` writes JSON: a summary and one row per check (`passed`,
`failed`, `skipped`, or `error (setup)` when it could not start, with the failure's message).

## The credentials file

TOML, one section per party. A secret may be inline (`token`, `signing_key`) or in a file next to it (`token_file`,
`signing_key_file`). The suite never prints them.

```toml
[owner]          # role owner: the person the asks are for
token_file = "owner.token"
[agent]          # role agent: files items and asks; the recipient
token_file = "agent.token"
[other_agent]    # a second agent, for scoping and refusals
token_file = "other-agent.token"
[authority]      # role answer_authority, listed in the Ledger with this key's public half
token_file = "authority.token"
signing_key_file = "authority.seed"   # the Ed25519 32-byte seed, base64url
[dispatcher]     # role dispatcher
token_file = "dispatcher.token"
[other_owner]    # a second owner in the same tenant: a principal only
principal = "person:someone-else"
[read_only]      # a read-only credential (one check; without it the run is incomplete, exit 6)
token_file = "reader.token"
[evidence]       # a pointer target the test instance can verify; only when discovery declares pointer_schemes
pointer_uri = "artifact:conformance/report"
pointer_version = "v3"
pointer_sha256 = "<the target's sha256, hex>"
```

All parties must be in one tenant and see all of it (no narrower scope), no `agent` credential may also hold `owner`, `answer_authority` or `dispatcher`, and the
agent credentials must not be bound to one session (the suite claims from several sessions; session binding is for
the implementation's own tests; `--read-only` accepts a bound one). When discovery declares `pointer_schemes`,
`[evidence]` is required; a Ledger that keeps no pointers leaves it out and misses nothing.
The suite reads discovery first and sends no credential unless the document is `ledger-api/1` and its `rest_base` is on
the origin given with `--url`. `niuu.ledger_api.statement.public_key_b64url` gives the public key to list for the
authority.

## `--read-only`: Forge's start checks

Only the checks marked read-only run: discovery, `whoami` for every credential given, unauthenticated refusals, an
unknown field on `whoami`, every view for the owner and the feed. They make no write call, so they may run against a
live Ledger with one credential; `[owner]` must give at least `principal = …` (for the views). Forge's own start check
is the pytest-free `niuu.ledger_api.startcheck` ([discovery.md](discovery.md)).

`--max-send-bytes` (default 16 MiB) bounds the largest body a
check sends; the oversized-evidence check is skipped, and says why, when `max_evidence_bytes` needs more.

## What the checks cover

| Module | Promise | Checks |
|---|---|---|
| `check_discovery` | discovery, identity, read profile | document and schema, no credential needed, roles (agents hold no owner, authority or dispatcher role), 401s, closed inputs, views, feed order |
| `check_items` | 1 items | scoped producer keys (same, conflict, per producer), request-id replay and reuse (key order ignored, per caller, bound to its call), item revision, not found, closed items, read-only writes, owners act on their own items only, no agent as an owner, unknown calls |
| `check_asks` | 2 asks | fields, asking agent from the credential, recipient, recomputed digest, one ask per item, invalid terms write nothing (a default where text is required included), revisions and their digest, who may revise or withdraw, withdrawal is final, consequences (a new dependent, a new title) make a new revision, options named by dependents keep their meaning |
| `check_answers` | 3 answers | acceptance and receipt together, agents and owners never answer, foreign authority, wrong key, tampering, mismatched request id, unsorted options, other owner, tenant or item, first answer stands, outcome-unknown retry replays, retry with another answer refused, stale taps (revision and digest), withdrawn, Ready only, answers that do not fit, declared text and many options, one acceptance under concurrency, concurrent retries agree |
| `check_protection` | 4 conditional edges | protected close with an open ask, conditional edge required (both orders, and after an answer or a withdrawal), condition names the ask and its options, protected while pending, released by a permitting answer and not recalled, blocked by rejection and by withdrawal with every bypass protected, only the owner or an authority reopens an answer, a revision reopens a blocked edge, edges added after an answer follow it, titles of an answered ask's dependents and of answered approvals (other answered items stay free), cycles, plain edges stay free |
| `check_defaults` | 3 defaults and timers | permission needed, only authorities permit, permission bound to the revision and digest seen, not due, exact default, due and permitted, stale timer after a revision (permission reset), a default racing an explicit answer and a withdrawal, after withdrawal |
| `check_delivery` | 5 delivery | dispatcher lists and records, recipient-only claims, exclusive claim and single outcome, the claim carries the acceptance, ack needs a claim, concurrent claims, unknown then released (naming the claim), retried claims re-checked, supersession of every outstanding state, a claim racing a revision, settled receipts kept, agents see their own |
| `check_views_feed` | 6, 7 views and feed | ready, waiting, awaiting_owner, needs_followup, owner scoping, paging, every change exactly once and in order, foreign cursors, every event names its item |
| `check_evidence` | 8 evidence | copies kept byte for byte and digested, verifiable pointers pinned and wrong hashes refused, unkept pointers and oversized copies refuse the write |

Every answer of every check is also checked against the contract: its output schema (extra fields are allowed), and for
a refusal the Error schema, the code's HTTP status and whether the call may answer that code. A Ledger whose discovery
declares the version of this contract (`1.0`) may use only the states, roles, event types and codes the contract names;
one that declares a later `1.x` may add some, and the suite reads them leniently.
A race is judged on every request's answer: a request that got none fails the check. Races against a default timer
start only once the Ledger itself accepted a probe default opened after the raced ask, so neither a lagging clock nor
a slow Ledger can turn a race into a sequence; a default due more than 60 s away fails the check.

Added in review round 2: an owner's edge onto an answered ask follows it while an agent's is protected; dependent
titles and item bodies make new revisions and the relative default re-counts; fractional default durations;
cross-owner edge removal; a blocked dependent waits and refuses answers; revocation, digest-only mismatch, and
defaults racing revisions and revocations; a released claim's replay; correlated delivery and edge events; cursors
that must advance; pointers with a missing version; evidence kept across revisions.

The default timer checks wait for a two-second default to fall due; a full run takes about half a minute against a
local instance.

## How niuu tests the suite

`tests/test_niuu/ledger_api/` runs the suite against a test-only, in-memory reference Ledger (green), and against
deliberately broken variants of it: agents allowed to answer, no stale check, a race window between check and write,
withdrawal lifting protection, no request-id replay, unchecked defaults, plain edges allowed after an answer,
permissions for any revision, consequences not bound to the revision, stale claims replayed, options reworded under a
dependent, agents reopening answers, agents hanging work on answers, `ask_answered` without the current ask, a
default's receipt lost, defaults counted again only for new edges, an extra event type the contract does not name,
dependents of an answered ask retitled (every one, or only the blocked ones), an answered approval retitled (every
one, or only the refused ones), titles and bodies protected too widely, a dependent's body making a new revision, an
agent as an item's owner, receipts without a cause, events without their item. Each must turn the named checks red.
