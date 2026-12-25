# ledger-api/1 — the machine-readable contract

The plain-language contract is [docs/ledger-api/](../../../docs/ledger-api/README.md). This folder is the source of
truth for shapes; consumers vendor it at a pinned niuu commit, hash per file, and never edit their copy.

| File | What |
|---|---|
| `schemas/ledger-api.schema.json` | JSON Schema 2020-12: shared definitions, then `<call>.input` and `<call>.output` for every call, `Discovery`, `Statement`, `Error` |
| `calls.json` | every call: name, write or read, roles, MCP or not, summary, error codes |
| `errors.json` | every error code with its HTTP status and meaning |
| `openapi.json` | OpenAPI 3.1, **generated** from the three files above |
| `mcp-tools.json` | the MCP tool list, **generated** (`ledger_{call}` for each call marked `mcp`) |

Regenerate after editing: `python -m niuu.ledger_api.generate` (niuu's tests fail when the generated files are stale).
