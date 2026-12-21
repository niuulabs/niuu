"""Generate openapi.json and mcp-tools.json from calls.json, errors.json and the schema file.

``python -m niuu.ledger_api.generate`` rewrites them in contracts/ledger-api/v1; ``--check``
fails when they are out of date (niuu's tests run the check).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from niuu.ledger_api import contract

SCHEMA_REF = "schemas/ledger-api.schema.json"
MCP_DESCRIPTION = (
    "The MCP tools of a Ledger that declares the mcp capability: one per call marked mcp in "
    "calls.json, named ledger_{call}, same input and result. Writes are idempotent by "
    "request_id. answer, default_permit and delivery_record are never offered: agents never "
    "answer, permit defaults or record deliveries."
)


def _ref(definition: str) -> dict[str, str]:
    return {"$ref": f"{SCHEMA_REF}#/$defs/{definition}"}


def openapi() -> dict[str, Any]:
    errors = contract.errors()
    paths: dict[str, Any] = {
        "/.well-known/ledger-api": {
            "servers": [{"url": "/", "description": "the Ledger's origin"}],
            "get": {
                "operationId": "discovery",
                "summary": "The discovery document (no credential, no data).",
                "security": [],
                "responses": {
                    "200": {
                        "description": "Discovery",
                        "content": {"application/json": {"schema": _ref("Discovery")}},
                    }
                },
            },
        }
    }
    for call in contract.calls():
        responses: dict[str, Any] = {
            "200": {
                "description": "Success",
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["ok", "result"],
                            "properties": {
                                "ok": {"const": True},
                                "result": _ref(f"{call.name}.output"),
                            },
                        }
                    }
                },
            }
        }
        codes = sorted(set(call.errors) | {"rate_limited", "internal", "unavailable"})
        by_status: dict[int, list[str]] = {}
        for code in codes:
            by_status.setdefault(errors[code]["status"], []).append(code)
        for status, named in sorted(by_status.items()):
            responses[str(status)] = {
                "description": " | ".join(named),
                "content": {"application/json": {"schema": _ref("Error")}},
            }
        paths[f"/{call.name}"] = {
            "post": {
                "operationId": call.name,
                "summary": call.summary,
                "x-ledger-roles": list(call.roles),
                "x-ledger-write": call.write,
                "x-ledger-mcp": call.mcp,
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": _ref(f"{call.name}.input")}},
                },
                "responses": responses,
            }
        }
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "ledger-api",
            "version": "1.0",
            "description": "The Ledger API, generated from calls.json, errors.json and "
            f"{SCHEMA_REF}. Call paths are relative to the discovery document's rest_base.",
        },
        "servers": [
            {
                "url": "{rest_base}",
                "variables": {
                    "rest_base": {
                        "default": "/ledger-api/v1",
                        "description": "discovery's rest_base",
                    }
                },
            }
        ],
        "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}},
        "security": [{"bearer": []}],
        "paths": paths,
    }


def mcp_tools() -> dict[str, Any]:
    tools = []
    for call in contract.calls():
        if not call.mcp:
            continue
        tools.append(
            {
                "name": f"ledger_{call.name}",
                "call": call.name,
                "description": call.summary,
                "inputSchema": _ref(f"{call.name}.input"),
                "outputSchema": _ref(f"{call.name}.output"),
                "annotations": {"readOnlyHint": not call.write, "idempotentHint": True},
            }
        )
    return {
        "api": "ledger-api",
        "major": contract.MAJOR,
        "description": MCP_DESCRIPTION,
        "tools": tools,
    }


def rendered() -> dict[str, str]:
    return {
        "openapi.json": json.dumps(openapi(), indent=2, ensure_ascii=False) + "\n",
        "mcp-tools.json": json.dumps(mcp_tools(), indent=2, ensure_ascii=False) + "\n",
    }


def stale_files(folder: Path) -> list[str]:
    return [
        name
        for name, text in rendered().items()
        if not (folder / name).is_file() or (folder / name).read_text(encoding="utf-8") != text
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="fail when the generated files are out of date"
    )
    parser.add_argument(
        "--dir", type=Path, help="where the generated files live (default: the contract folder)"
    )
    args = parser.parse_args(argv)
    folder = args.dir or contract.contract_dir()
    if args.check:
        stale = stale_files(folder)
        if stale:
            print(
                f"out of date: {', '.join(stale)}; run python -m niuu.ledger_api.generate",
                file=sys.stderr,
            )
            return 1
        return 0
    for name, text in rendered().items():
        (folder / name).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
