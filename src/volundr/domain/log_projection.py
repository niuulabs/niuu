"""Reduce a stored log payload to the top-level keys a reader asked for."""

from typing import Any


def project_payload(payload: dict[str, Any], keys: frozenset[str]) -> dict[str, Any] | None:
    """*payload* reduced to *keys*, null values left out; ``None`` when none remain.

    The same rule the SQL adapter applies in its query (``jsonb_each`` keeping the
    named keys whose value is not JSON null), so fakes and Postgres agree.
    """
    kept = {key: payload[key] for key in sorted(keys) if payload.get(key) is not None}
    if not kept:
        return None
    return kept
