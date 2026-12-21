"""The Ledger API contract files (contracts/ledger-api/v1) as Python objects and validators.

In a source checkout the files are read from the repository's ``contracts/`` folder; an
installed wheel carries the same files inside this package (pyproject force-include). The
two are the same bytes: there is one source.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

MAJOR = 1
SCHEMA_FILE = "schemas/ledger-api.schema.json"
#: Where an installed wheel keeps the contract (pyproject.toml force-include).
_PACKAGED = Path(__file__).parent / "_contract" / f"v{MAJOR}"
#: Where a source checkout keeps it.
_SOURCE = Path(__file__).resolve().parents[3] / "contracts" / "ledger-api" / f"v{MAJOR}"


class ContractNotFoundError(RuntimeError):
    """Neither the packaged nor the source copy of the contract is present."""


@dataclass(frozen=True)
class CallDef:
    name: str
    write: bool
    mcp: bool
    roles: tuple[str, ...]
    summary: str
    errors: tuple[str, ...]


def contract_dir() -> Path:
    """The folder holding ``calls.json``, ``errors.json`` and ``schemas/``."""
    for candidate in (_PACKAGED, _SOURCE):
        if (candidate / "calls.json").is_file():
            return candidate
    raise ContractNotFoundError(
        f"the ledger-api/{MAJOR} contract is missing: looked in {_PACKAGED} and {_SOURCE}; "
        "reinstall niuu or run from a full checkout"
    )


def _load(name: str) -> Any:
    return json.loads((contract_dir() / name).read_text(encoding="utf-8"))


@cache
def schema_document() -> dict[str, Any]:
    return _load(SCHEMA_FILE)


@cache
def calls() -> tuple[CallDef, ...]:
    return tuple(
        CallDef(
            name=c["name"],
            write=c["write"],
            mcp=c["mcp"],
            roles=tuple(c["roles"]),
            summary=c["summary"],
            errors=tuple(c["errors"]),
        )
        for c in _load("calls.json")["calls"]
    )


@cache
def errors() -> dict[str, dict[str, Any]]:
    return _load("errors.json")["errors"]


def call(name: str) -> CallDef:
    for c in calls():
        if c.name == name:
            return c
    raise KeyError(f"no ledger-api call named {name!r}")


def _open(node: Any) -> Any:
    """The schema with every ``additionalProperties: false`` lifted (how a reader takes outputs)."""
    if isinstance(node, dict):
        return {
            k: _open(v) for k, v in node.items() if not (k == "additionalProperties" and v is False)
        }
    if isinstance(node, list):
        return [_open(v) for v in node]
    return node


@cache
def validator(definition: str, *, lenient: bool = False) -> Draft202012Validator:
    """A validator for one ``$defs`` entry, resolving references within the schema file.

    ``lenient`` accepts members the schema does not name: outputs may gain fields in 1.x
    (docs/ledger-api/versioning.md), so a reader checks outputs leniently and inputs strictly.
    """
    document = schema_document()
    if definition not in document["$defs"]:
        raise KeyError(f"no schema definition {definition!r}")
    defs = _open(document["$defs"]) if lenient else document["$defs"]
    schema = {"$ref": f"#/$defs/{definition}", "$defs": defs}
    return Draft202012Validator(schema, format_checker=FormatChecker())


#: Codes any call may answer besides its own list: refusals before the call is reached
#: (unauthenticated, validation_failed) and the service's own state.
UNIVERSAL_ERRORS = (
    "unauthenticated",
    "validation_failed",
    "rate_limited",
    "internal",
    "unavailable",
)


def allowed_errors(name: str) -> set[str]:
    """The codes a call may answer: its own, the universal ones, forbidden for writes."""
    definition = call(name)
    codes = set(definition.errors) | set(UNIVERSAL_ERRORS)
    if definition.write:
        codes.add("forbidden")
    return codes


def schema_errors(definition: str, value: Any, *, lenient: bool = False) -> list[str]:
    """Every way ``value`` fails the definition, as ``path: message`` lines (empty when valid)."""
    checker = validator(definition, lenient=lenient)
    found = sorted(checker.iter_errors(value), key=lambda e: list(e.absolute_path))
    return [f"{'/'.join(str(p) for p in e.absolute_path) or '(root)'}: {e.message}" for e in found]
