"""The conformance suite, run against the test-only reference Ledger: green, and catching each
mutant."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from cli.commands.ledger import create_ledger_commands
from niuu.ledger_api.conformance.harness import CredentialsError, load_credentials
from niuu.ledger_api.conformance.runner import run_conformance
from tests.test_niuu.ledger_api.conftest import Served

#: Each broken promise, the checks that must catch it, and a -k filter to keep the run short.
MUTANTS = {
    "agent_answers": (
        "check_answers",
        {"test_agents_never_answer", "test_owner_credential_does_not_answer_directly"},
    ),
    "no_stale_check": (
        "check_answers or check_defaults",
        {"test_stale_tap_is_refused", "test_timer_for_an_earlier_revision_is_stale"},
    ),
    "race_window": (
        "concurren or racing",
        {
            "test_one_acceptance_under_concurrency",
            "test_default_racing_an_explicit_answer",
            "test_concurrent_claims",
        },
    ),
    "withdraw_unprotects": ("check_protection", {"test_withdrawal_blocks_and_stays_protected"}),
    "no_replay": (
        "check_items or retr",
        {"test_request_id_replays_and_reuse_is_refused", "test_outcome_unknown_retry_replays"},
    ),
    "default_unchecked": (
        "check_defaults",
        {
            "test_default_needs_permission",
            "test_default_not_due",
            "test_default_must_be_the_default_option",
        },
    ),
}


def _run(served: Served, tmp_path: Path, **kw) -> tuple[int, dict]:
    report = tmp_path / "report.json"
    code = run_conformance(
        url=served.url, credentials=served.credentials, report=report, concurrency=6, **kw
    )
    return code, json.loads(report.read_text())


def _failed(report: dict) -> set[str]:
    return {
        r["id"].split("::")[-1]
        for r in report["results"]
        if not r["outcome"].startswith(("passed", "skipped"))
    }


def test_full_suite_passes(serve_ledger: Callable[..., Served], tmp_path: Path) -> None:
    code, report = _run(serve_ledger(), tmp_path)
    assert code == 0, _failed(report)
    assert report["summary"] == {"passed": len(report["results"])}
    assert len(report["results"]) >= 80


def test_read_only_profile_writes_nothing(
    serve_ledger: Callable[..., Served], tmp_path: Path
) -> None:
    served = serve_ledger(sections=("authority",))
    text = served.credentials.read_text() + '\n[owner]\nprincipal = "person:alex"\n'
    served.credentials.write_text(text)
    code, report = _run(served, tmp_path, read_only=True)
    assert code == 0, _failed(report)
    assert report["read_only"] is True and len(report["results"]) >= 10
    assert served.ledger.s.items == {} and served.ledger.s.events == []


@pytest.mark.parametrize("mutation", sorted(MUTANTS))
def test_suite_catches_broken_promises(
    serve_ledger: Callable[..., Served], tmp_path: Path, mutation: str
) -> None:
    select, must_fail = MUTANTS[mutation]
    code, report = _run(serve_ledger(frozenset({mutation})), tmp_path, select=select)
    assert code != 0
    assert must_fail <= _failed(report), (mutation, _failed(report))


def test_no_discovery_fails_every_check(tmp_path: Path) -> None:
    creds = tmp_path / "c.toml"
    creds.write_text('[owner]\ntoken = "t"\n')
    report = tmp_path / "r.json"
    code = run_conformance(
        url="http://127.0.0.1:9",
        credentials=creds,
        report=report,
        timeout_s=2,
        select="check_discovery",
    )
    assert code != 0
    results = json.loads(report.read_text())["results"]
    assert results and all(r["outcome"].startswith("error") for r in results)


def test_credentials_file_rules(tmp_path: Path) -> None:
    key = tmp_path / "key"
    key.write_text("x" * 43)
    good = tmp_path / "good.toml"
    good.write_text('[agent]\ntoken_file = "tok"\n[authority]\ntoken = "a"\n')
    (tmp_path / "tok").write_text("secret\n")
    loaded = load_credentials(good)
    assert loaded["agent"].token == "secret" and loaded["authority"].signing_key is None
    for text in (
        '[agent]\ntoken = "a"\ntoken_file = "b"\n',
        '[agent]\ncolour = "x"\n',
        'agent = "x"\n',
    ):
        bad = tmp_path / "bad.toml"
        bad.write_text(text)
        with pytest.raises(CredentialsError):
            load_credentials(bad)


def test_missing_party_is_reported(serve_ledger: Callable[..., Served], tmp_path: Path) -> None:
    served = serve_ledger(sections=("owner", "agent"))
    code, report = _run(served, tmp_path, select="test_item_fields_and_revision")
    assert code != 0
    assert "no token for" in report["results"][0]["detail"]


def test_cli_runs_the_suite(serve_ledger: Callable[..., Served], tmp_path: Path) -> None:
    served = serve_ledger()
    report = tmp_path / "cli.json"
    runner = CliRunner()
    app = typer.Typer()
    app.add_typer(create_ledger_commands(), name="ledger")
    result = runner.invoke(
        app,
        [
            "ledger",
            "conformance",
            "--url",
            served.url + "/.well-known/ledger-api",
            "--token-file",
            str(served.credentials),
            "--report",
            str(report),
            "-k",
            "check_discovery",
            "--read-only",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(report.read_text())["summary"]["passed"] >= 10
    missing = runner.invoke(
        app, ["ledger", "conformance", "--url", served.url, "--token-file", str(tmp_path / "none")]
    )
    assert missing.exit_code != 0 and "is not a file" in missing.output
    low = runner.invoke(
        app,
        [
            "ledger",
            "conformance",
            "--url",
            served.url,
            "--token-file",
            str(served.credentials),
            "--concurrency",
            "1",
        ],
    )
    assert low.exit_code != 0 and "at least 2" in low.output
