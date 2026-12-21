"""Run the conformance suite in-process (``niuu ledger conformance`` and niuu's own tests)."""

from __future__ import annotations

from pathlib import Path

CHECKS_DIR = Path(__file__).parent / "checks"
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
    max_send_bytes: int = 16 * 1024 * 1024,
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
    return int(pytest.main(args))
