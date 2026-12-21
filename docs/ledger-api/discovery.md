# The discovery document

Every Ledger serves `GET /.well-known/ledger-api` at its origin: JSON, readable **without a credential**, holding no
data. Schema: `#/$defs/Discovery` in `contracts/ledger-api/v1/schemas/ledger-api.schema.json`.

```json
{
  "api": "ledger-api",
  "version": "1.0",
  "implementation": {"name": "lexi-ledger", "version": "0.2.0"},
  "rest_base": "/ledger-api/v1",
  "mcp": {"url": "/ledger-api/v1/mcp", "transport": "streamable-http"},
  "sign_in": {"scheme": "bearer", "docs": "https://…/how-to-get-a-token"},
  "capabilities": ["mcp", "native_contract"],
  "kinds": ["task", "decision", "approval", "waiting", "commitment", "idea"],
  "limits": {"max_options": 8, "max_evidence_bytes": 10485760, "max_page": 200},
  "evidence": {"pointer_schemes": ["artifact"]}
}
```

| Field | Meaning |
|---|---|
| `api`, `version` | Always `ledger-api`; `1.<minor>`, the highest minor implemented in full. A client refuses another major. |
| `implementation` | Name and version, for reports only; never branched on. |
| `rest_base` | `POST {rest_base}/{call}`. Absolute, or a path on the discovery URL's origin. |
| `mcp` | Present when the Ledger offers the MCP tools (capability `mcp`). |
| `sign_in` | Always a Bearer credential in `1`; `docs` says how to obtain one. |
| `capabilities` | Optional capabilities it implements ([capabilities.md](capabilities.md)). |
| `kinds` | Every item kind it accepts; must contain `task`, `decision`, `approval`, `waiting`. |
| `limits` | `max_options` (at least 8, at most 16), `max_evidence_bytes` per evidence copy, `max_page` (the largest `limit` a page honours; a larger one is `validation_failed`). |
| `evidence.pointer_schemes` | URI schemes whose pointers it keeps durably; may be empty. |

## How Forge uses it

Forge's `ledger:` configuration names the discovery URL (and the credentials). At start Forge reads the document,
refuses a major version other than 1, and runs the suite's **read-only** checks
(`niuu ledger conformance --read-only`): discovery, `whoami`, the views and the feed, with no write. A Ledger that fails
them is a fatal configuration error for Forge's Ledger loop, never a silent fallback to today's cards (that is the
`ledger.enabled` switch's job).
