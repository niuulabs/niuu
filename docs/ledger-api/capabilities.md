# Optional capabilities

The eight core promises ([README.md](README.md)) are required of every Ledger and tested by the suite. Anything else
is a **capability** a Ledger may declare in its discovery document's `capabilities`. A call that needs a capability the
Ledger does not declare answers `unsupported` (501). A client checks discovery before relying on one.

| Capability | What it adds |
|---|---|
| `mcp` | The MCP endpoint in discovery's `mcp`, offering the tools of `mcp-tools.json`. Forge offers it to sessions that hold a verified credential. |
| `native_contract` | The implementation also serves its own, wider contract (Lexi's: objectives, habits, the brief). Its calls are outside `ledger-api` and never needed by Forge. |
| `adoption` | A coordinator principal may adopt an ask whose asking session is gone, or a legacy ask with no verified origin, becoming its asking agent. The mechanism is the implementation's; the suite does not test it in `1.0`. |
| `extra_kinds` | Kinds beyond the core four (listed in `kinds`). |
| `protects.{call}` | This Ledger refuses agents more writes of that call as `protected` than 1.0 lists (for example `protects.item_update`: an agent may not edit a task its owner wrote). Only write calls; never the owner or an answer authority. The suite marks what it cannot check because of it as skipped. |
| `api.v2` | The Ledger also serves `ledger-api/2` (future). |

Names are lowercase, dotted, at most 64 characters. A new capability is a `1.x` addition; promoting one into the core
is a break.
