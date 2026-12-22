"""The Ledger API contract files (contracts/ledger-api/v1) as Python objects and validators.

In a source checkout the files are read from the repository's ``contracts/`` folder; an
installed wheel carries the same files inside this package (pyproject force-include). The
two are the same bytes: there is one source.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

MAJOR = 1
#: The version these files describe (discovery's `version`).
VERSION = "1.0"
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


def _open(node: Any, *, exact: bool) -> Any:
    """The schema as a reader takes outputs: members and enum values it does not name are allowed.

    1.x may add output fields, event types, roles, states and kinds (versioning.md), so a
    1.0 reader lifts ``additionalProperties: false`` and every ``enum``; ``const`` stays.
    ``exact`` keeps the enums: a Ledger of the contract's own version has no newer values.
    An ``if`` is kept whole: its enum says which values a rule is about, it limits none.
    """
    if isinstance(node, dict):
        return {
            k: v if k == "if" else _open(v, exact=exact)
            for k, v in node.items()
            if not (k == "additionalProperties" and v is False) and (exact or k != "enum")
        }
    if isinstance(node, list):
        return [_open(v, exact=exact) for v in node]
    return node


_RFC3339 = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]([01]\d|2[0-3]):[0-5]\d)$",
    re.IGNORECASE | re.ASCII,
)


def parse_timestamp(value: str) -> datetime:
    """A contract Timestamp as an aware datetime (``ValueError`` when it is not RFC 3339)."""
    if not _RFC3339.match(value):
        raise ValueError(f"{value!r} is not an RFC 3339 date-time with an offset")
    return datetime.fromisoformat(value.upper().replace("Z", "+00:00"))


#: Formats checked by this module itself, so no optional jsonschema extra is needed.
FORMATS = FormatChecker(formats=())


@FORMATS.checks("date-time", raises=ValueError)
def _date_time(value: object) -> bool:
    """RFC 3339 date-time with an offset (what the contract's Timestamp means)."""
    if not isinstance(value, str):
        return True
    parse_timestamp(value)
    return True


@cache
def validator(
    definition: str, *, lenient: bool = False, exact: bool = False
) -> Draft202012Validator:
    """A validator for one ``$defs`` entry, resolving references within the schema file.

    ``lenient`` accepts members the schema does not name: outputs may gain fields in 1.x
    (docs/ledger-api/versioning.md), so a reader checks outputs leniently and inputs strictly.
    ``exact`` (with ``lenient``) still refuses enum values the schema does not name.
    """
    document = schema_document()
    if definition not in document["$defs"]:
        raise KeyError(f"no schema definition {definition!r}")
    defs = _open(document["$defs"], exact=exact) if lenient else document["$defs"]
    schema = {"$ref": f"#/$defs/{definition}", "$defs": defs}
    return Draft202012Validator(schema, format_checker=FORMATS)


#: Codes any call may answer besides its own list: refusals before the call is reached
#: (unauthenticated, validation_failed) and the service's own state.
UNIVERSAL_ERRORS = (
    "unauthenticated",
    "validation_failed",
    "rate_limited",
    "internal",
    "unavailable",
)


#: Principals that work for people, and the roles that decide or steer for them.
_WORKERS = ("agent:", "session:")
_PEOPLES_ROLES = frozenset({"owner", "steward", "answer_authority"})


def misplaced_roles(principal: str, roles: Iterable[str]) -> list[str]:
    """The roles a credential of this principal may never hold (an agent's or a session's)."""
    return sorted(_PEOPLES_ROLES & set(roles)) if principal.startswith(_WORKERS) else []


#: Discovery's capability naming a call whose writes this Ledger protects beyond 1.0's list.
PROTECTS = "protects."


def protected_calls(discovery: dict[str, Any]) -> frozenset[str]:
    """The calls discovery declares as protected beyond what the contract lists."""
    names = (c for c in discovery["capabilities"] if c.startswith(PROTECTS))
    return frozenset(c.removeprefix(PROTECTS) for c in names)


def allowed_errors(name: str) -> set[str]:
    """The codes a call may answer: its own, the universal ones, forbidden for writes."""
    definition = call(name)
    codes = set(definition.errors) | set(UNIVERSAL_ERRORS)
    if definition.write:
        codes.add("forbidden")
    return codes


def schema_errors(
    definition: str, value: Any, *, lenient: bool = False, exact: bool = False
) -> list[str]:
    """Every way ``value`` fails the definition, as ``path: message`` lines (empty when valid)."""
    checker = validator(definition, lenient=lenient, exact=exact)
    found = sorted(checker.iter_errors(value), key=lambda e: list(e.absolute_path))
    return [f"{'/'.join(str(p) for p in e.absolute_path) or '(root)'}: {e.message}" for e in found]
