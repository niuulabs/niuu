# Versioning

The API is `ledger-api`, major version **1**. Its contract lives in `contracts/ledger-api/v1/`.

- **`1.x` only adds.** A minor version may add calls, optional input fields, output fields, error codes, feed event
  types, view names, kinds and capabilities. It never removes or renames any of them, never makes an optional input
  required, never narrows what an input accepts and never changes what an existing field, code or call means.
  Two exceptions, before any Ledger accepted answers through 1.0: a plain `edge_add` onto a decision or an approval is
  refused, and such an edge from before is no longer met by `done` ([decision 32](decisions.md)); `ask_open` on work is
  refused, and where such an ask is there already, `ask_revise` and an answer are too (decision 34).
- **A break is `2`.** It gets its own folder (`contracts/ledger-api/v2/`), its own discovery version and its own suite.
  A Ledger may serve both majors during a migration by naming both in discovery's `versions` capability
  (`api.v2`, see [capabilities.md](capabilities.md)).
- **Clients** ignore output fields they do not know, treat an unknown error code by its HTTP status, and refuse a
  discovery document whose major version is not theirs (Forge refuses to start its Ledger loop against one).
- **Ledgers** refuse input fields they do not know (`validation_failed`): a client relying on a newer minor learns it
  at once instead of having its field silently ignored.
- Discovery's `version` is `1.<minor>`: the highest minor the Ledger implements in full. This document is **1.0**.
- **The suite follows the contract.** A change to a core promise changes the suite in the same commit; a minor version
  adds cases, it never makes an earlier case stricter.
- **Pinned copies.** Consumers (the Lexi monorepo) vendor this folder at a pinned niuu commit with a hash per file; a
  hand edit to a vendored copy is a defect, the fix lands here first.
