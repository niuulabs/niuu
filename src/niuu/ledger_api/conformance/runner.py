"""Run the conformance suite in-process (``niuu ledger conformance`` and niuu's own tests)."""

from __future__ import annotations

from pathlib import Path

from niuu.ledger_api.conformance.harness import DEFAULT_MAX_SEND_BYTES

CHECKS_DIR = Path(__file__).parent / "checks"
#: Every check that ran passed but some were skipped (a missing optional credential or
#: fixture, a body above --max-send-bytes): not a failure, and not conformance either.
INCOMPLETE_EXIT = 6
SUITE_INI = Path(__file__).parent / "suite.ini"


class SuiteUnavailableError(RuntimeError):
    """pytest is not installed where the suite runs."""


def run_conformance(
    *,
    url: str,
    credentials: Path,
    read_only: bool = False,
    report: Path | None = None,
    timeout_s: float = 30.0,
    concurrency: int = 8,
    max_send_bytes: int = DEFAULT_MAX_SEND_BYTES,
    select: str | None = None,
    extra_args: list[str] | None = None,
) -> int:
    """Run the suite against ``url``; the exit code is pytest's (0: every check passed)."""
    try:
        import pytest
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise SuiteUnavailableError(
            "the conformance suite needs pytest: install it next to niuu (pip install pytest)"
        ) from exc
    args = [
        str(CHECKS_DIR),
        "-c",
        str(SUITE_INI),
        "--rootdir",
        str(CHECKS_DIR),
        "-p",
        "niuu.ledger_api.conformance.plugin",
        "--ledger-url",
        url,
        "--ledger-credentials",
        str(credentials),
        "--ledger-timeout",
        str(timeout_s),
        "--ledger-concurrency",
        str(concurrency),
        "--ledger-max-send-bytes",
        str(max_send_bytes),
        "-q",
        "-rfE",
    ]
    if read_only:
        args.append("--ledger-read-only")
    if report is not None:
        args += ["--ledger-report", str(report)]
    if select:
        args += ["-k", select]
    args += extra_args or []
    code = int(pytest.main(args))
    from niuu.ledger_api.conformance import plugin

    skipped = [r for r in plugin.results() if r["outcome"] == "skipped"]
    if code == 0 and skipped:
        print(
            f"ledger-api conformance INCOMPLETE: {len(skipped)} check(s) skipped, so this run "
            "proves no conformance; see each skip's reason"
        )
        return INCOMPLETE_EXIT
    return code
