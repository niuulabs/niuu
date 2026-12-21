"""The pytest plugin behind ``niuu ledger conformance``: options, harness, report."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from niuu.ledger_api.conformance.harness import (
    FULL_PARTIES,
    Harness,
    build_harness,
    load_credentials,
)

READ_ONLY_MARK = "readonly"
#: The current run's results, for the report (one run per process at a time).
_RESULTS: list[dict[str, Any]] = []


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("ledger-api conformance")
    group.addoption("--ledger-url", help="the Ledger's origin or its discovery URL")
    group.addoption("--ledger-credentials", help="the suite's credentials file (TOML)")
    group.addoption("--ledger-read-only", action="store_true", help="only the read-only checks")
    group.addoption("--ledger-timeout", type=float, default=30.0, help="seconds per HTTP call")
    group.addoption(
        "--ledger-concurrency", type=int, default=8, help="parallel calls in the race checks"
    )
    group.addoption("--ledger-report", help="write a JSON report here")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", f"{READ_ONLY_MARK}: a check that writes nothing (Forge's start checks)"
    )
    _RESULTS.clear()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if not config.getoption("--ledger-read-only"):
        return
    keep = [i for i in items if i.get_closest_marker(READ_ONLY_MARK) is not None]
    drop = [i for i in items if i.get_closest_marker(READ_ONLY_MARK) is None]
    if drop:
        config.hook.pytest_deselected(items=drop)
    items[:] = keep


@pytest.fixture(scope="session")
def ledger(request: pytest.FixtureRequest) -> Iterator[Harness]:
    config = request.config
    url = config.getoption("--ledger-url")
    creds_path = config.getoption("--ledger-credentials")
    if not url or not creds_path:
        raise pytest.UsageError("--ledger-url and --ledger-credentials are required")
    credentials = load_credentials(Path(creds_path))
    read_only = config.getoption("--ledger-read-only")
    harness = build_harness(
        url=url,
        credentials=credentials,
        timeout_s=config.getoption("--ledger-timeout"),
        concurrency=config.getoption("--ledger-concurrency"),
        require=() if read_only else FULL_PARTIES,
    )
    try:
        if not read_only and harness.other_owner is None:
            raise pytest.UsageError("[other_owner] principal is required for a full run")
        yield harness
    finally:
        harness.close()


@pytest.fixture(autouse=True)
def _contract_shapes(request: pytest.FixtureRequest) -> Any:
    """Every answer a test received must match the contract's schemas and error table."""
    if "ledger" not in request.fixturenames:
        yield
        return
    harness: Harness = request.getfixturevalue("ledger")
    harness.clear_violations()
    yield
    found = harness.violations()
    harness.clear_violations()
    if found:
        pytest.fail("answers outside the contract:\n" + "\n".join(found[:20]), pytrace=False)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if report.when == "call" or report.outcome != "passed":
        # One row per check: its call, or the setup/teardown that failed or skipped it.
        results = _RESULTS
        if report.when != "call" and any(r["id"] == report.nodeid for r in results):
            return
        detail = _detail(report) if report.outcome != "passed" else ""
        results.append(
            {
                "id": report.nodeid,
                "outcome": _outcome(report),
                "detail": detail[:500],
            }
        )


def _outcome(report: pytest.TestReport) -> str:
    """passed, failed or skipped for a check's call; error (setup) when it could not even start."""
    if report.when == "call":
        return report.outcome
    if report.outcome == "failed":
        return f"error ({report.when})"
    return report.outcome


def _detail(report: pytest.TestReport) -> str:
    """The failure's own message (the assertion text), else the last line of its report."""
    crash = getattr(report.longrepr, "reprcrash", None)
    message = getattr(crash, "message", None)
    if isinstance(message, str) and message.strip():
        return " ".join(message.split())
    if isinstance(report.longrepr, tuple):  # a skip: (path, line, reason)
        return str(report.longrepr[2])
    text = report.longreprtext.strip()
    return text.splitlines()[-1] if text else ""


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    path = session.config.getoption("--ledger-report")
    if not path:
        return
    results = list(_RESULTS)
    summary: dict[str, int] = {}
    for r in results:
        key = r["outcome"].split(" ")[0]
        summary[key] = summary.get(key, 0) + 1
    report = {
        "api": "ledger-api/1",
        "url": session.config.getoption("--ledger-url"),
        "read_only": session.config.getoption("--ledger-read-only"),
        "finished_at": datetime.now(UTC).isoformat(),
        "summary": summary,
        "results": results,
    }
    Path(path).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


def pytest_report_header(config: pytest.Config) -> str:
    return f"ledger-api/1 conformance against {config.getoption('--ledger-url')}"
