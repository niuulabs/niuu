"""``niuu ledger`` commands: check that a service is a Ledger (docs/ledger-api/conformance.md).

niuu defines the Ledger API (``ledger-api/1``) and ships its conformance suite; it ships no
Ledger. ``niuu ledger conformance`` runs the suite, black box, against a Ledger's test
instance. ``--read-only`` runs only the checks that write nothing. Exit 0: every check passed;
1: a check failed; 6: none failed but some were skipped (incomplete, not conformance).
"""

from __future__ import annotations

from pathlib import Path

import typer

from niuu.ledger_api.conformance.harness import DEFAULT_MAX_SEND_BYTES


def create_ledger_commands() -> typer.Typer:
    app = typer.Typer(
        help="The Ledger API: conformance of a Ledger implementation.", no_args_is_help=True
    )

    @app.command("conformance")
    def conformance(
        url: str = typer.Option(
            ..., "--url", help="The Ledger's origin or its /.well-known/ledger-api URL."
        ),
        token_file: Path = typer.Option(
            ...,
            "--token-file",
            help="The suite's credentials file (TOML, one section per party; see "
            "docs/ledger-api/conformance.md).",
        ),
        read_only: bool = typer.Option(
            False, "--read-only", help="Only the checks that write nothing."
        ),
        report: Path | None = typer.Option(None, "--report", help="Write a JSON report here."),
        timeout: float = typer.Option(30.0, "--timeout", help="Seconds per HTTP call."),
        concurrency: int = typer.Option(
            8, "--concurrency", help="Parallel calls in the race checks."
        ),
        select: str | None = typer.Option(
            None, "-k", help="Run only checks matching this pytest expression."
        ),
        max_send_bytes: int = typer.Option(
            DEFAULT_MAX_SEND_BYTES,
            "--max-send-bytes",
            help="The largest request body a check sends; a check needing more is skipped "
            "and the run exits 6 (incomplete).",
        ),
    ) -> None:
        """Run the ledger-api/1 conformance suite against a Ledger's test instance."""
        from niuu.ledger_api.conformance.runner import run_conformance

        path = token_file.expanduser()
        if not path.is_file():
            raise typer.BadParameter(f"{path} is not a file", param_hint="--token-file")
        if concurrency < 2:
            raise typer.BadParameter("the race checks need at least 2", param_hint="--concurrency")
        code = run_conformance(
            url=url,
            credentials=path,
            read_only=read_only,
            report=report,
            timeout_s=timeout,
            concurrency=concurrency,
            select=select,
            max_send_bytes=max_send_bytes,
        )
        raise typer.Exit(code)

    return app
