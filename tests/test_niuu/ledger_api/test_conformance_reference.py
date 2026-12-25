"""The conformance suite, run against the test-only reference Ledger: green, and catching each
mutant."""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import typer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from typer.testing import CliRunner

from cli.commands.ledger import create_ledger_commands
from niuu.ledger_api import contract
from niuu.ledger_api.canonical import terms_digest
from niuu.ledger_api.client import LedgerCallError, LedgerClient, Reply
from niuu.ledger_api.conformance.harness import CredentialsError, Harness, load_credentials
from niuu.ledger_api.conformance.runner import run_conformance
from niuu.ledger_api.statement import build_statement, sign_statement
from tests.test_niuu.ledger_api.conftest import Served
from tests.test_niuu.ledger_api.reference_ledger import Credential, Edge, ReferenceLedger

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
    "plain_edge_after_answer": (
        "check_protection",
        {"test_plain_edge_refused_after_answer_or_withdrawal"},
    ),
    "approval_takes_one_tap": ("check_items", {"test_an_approval_never_takes_one_tap"}),
    "approval_takes_one_tap_in_views": (
        "check_items",
        {"test_an_approval_never_takes_one_tap"},
    ),
    "plain_edge_onto_a_decision": (
        "check_protection",
        {"test_work_never_waits_plainly_for_a_decision"},
    ),
    "plain_edge_onto_an_approval": (
        "check_protection",
        {"test_work_never_waits_plainly_for_a_decision"},
    ),
    "plain_edge_onto_a_closed_decision": (
        "check_protection",
        {"test_work_never_waits_plainly_for_a_closed_decision"},
    ),
    "plain_edge_onto_asked_work": (
        "check_protection",
        {
            "test_hard_dependency_on_an_ask_must_be_conditional",
            "test_plain_edge_refused_after_answer_or_withdrawal",
        },
    ),
    "plain_edge_onto_closed_asked_work": (
        "check_protection",
        {"test_plain_edge_refused_after_answer_or_withdrawal"},
    ),
    "ask_on_a_task": ("check_protection", {"test_work_carries_no_ask"}),
    "ask_on_a_commitment": ("check_protection", {"test_work_carries_no_ask"}),
    "ask_on_work_by_its_owner": ("check_protection", {"test_work_carries_no_ask"}),
    "permit_any_revision": ("check_defaults", {"test_permission_is_bound_to_the_terms_seen"}),
    "unbound_consequences": ("check_asks", {"test_consequences_are_bound_to_the_revision"}),
    "replay_stale_claim": ("check_delivery", {"test_replayed_claim_is_rechecked"}),
    "options_mutable": ("check_asks", {"test_options_named_by_dependents_keep_their_meaning"}),
    "agent_reopens": ("check_protection", {"test_only_decider_or_authority_reopens_an_answer"}),
    "late_edge_release": ("check_protection", {"test_edge_added_after_the_answer"}),
    "bare_ask_answered": ("check_answers", {"test_first_answer_stands"}),
    "lost_default_receipt": (
        "check_defaults",
        # Not the races: when the explicit answer wins one, its receipt is kept.
        {"test_due_permitted_default_is_accepted"},
    ),
    "rebase_on_edges_only": ("check_asks", {"test_consequences_are_bound_to_the_revision"}),
    "late_retitle": ("check_protection", {"test_agents_cannot_retitle_dependents_of_an_answer"}),
    "late_retitle_if_blocked": (
        "check_protection",
        {"test_agents_cannot_retitle_dependents_of_an_answer"},
    ),
    "retitle_locked": (
        "check_protection",
        {
            "test_decider_and_authority_retitle_dependents_of_an_answer",
            "test_only_titles_of_dependents_are_protected",
        },
    ),
    "approval_retitle": ("check_protection", {"test_answered_approvals_keep_their_title"}),
    "approval_retitle_if_refused": (
        "check_protection",
        {"test_answered_approvals_keep_their_title"},
    ),
    "asked_titles_locked": ("check_protection", {"test_other_answered_items_may_be_retitled"}),
    "dependent_body_revises": ("check_asks", {"test_consequences_are_bound_to_the_revision"}),
    "reason_optional": ("check_items", {"test_every_item_says_why_it_exists"}),
    "reason_outside_key": ("check_items", {"test_the_reason_stays_as_it_was_given"}),
    "reason_follows_updates": ("check_items", {"test_the_reason_stays_as_it_was_given"}),
    "agents_own_nothing": ("check_items", {"test_an_agent_files_work_for_another_agent"}),
    "item_owner_protects": (
        "check_protection",
        {
            "test_an_agent_that_owns_the_items_decides_nothing",
            "test_a_person_who_owns_the_items_decides_nothing",
            "test_handing_items_over_moves_no_say",
        },
    ),
    "steward_decides": (
        "check_protection",
        {"test_handing_items_over_moves_no_say", "test_a_steward_closes_but_does_not_decide"},
    ),
    "steward_cannot_close": (
        "check_protection",
        {"test_a_steward_closes_but_does_not_decide"},
    ),
    "close_releases": ("check_protection", {"test_a_steward_closes_but_does_not_decide"}),
    "first_ask_only": (
        "check_protection",
        {"test_a_step_on_several_asks_needs_the_decider_of_each"},
    ),
    "owner_protects_after_answer": (
        "check_protection",
        {"test_a_person_who_owns_the_items_decides_nothing"},
    ),
    "close_protected_for_good": (
        "check_protection",
        {
            "test_an_answer_releases_the_work_for_good",
            "test_dropping_after_a_withdrawal",
            "test_rejecting_answer_blocks_and_stays_protected",
        },
    ),
    "done_after_a_no": (
        "check_protection",
        {
            "test_rejecting_answer_blocks_and_stays_protected",
            "test_work_under_two_asks_needs_both",
        },
    ),
    "done_after_a_withdrawal": (
        "check_protection",
        {"test_withdrawal_blocks_and_stays_protected"},
    ),
    "one_yes_is_enough": ("check_protection", {"test_work_under_two_asks_needs_both"}),
    "changed_answer_undelivered": (
        "check_delivery",
        {"test_a_changed_answer_is_delivered_too"},
    ),
    "withdrawn_item_locked": (
        "check_protection",
        {"test_an_asked_item_closes_after_its_ask_is_withdrawn"},
    ),
    "one_decider_closes": (
        "check_protection",
        {"test_a_step_on_several_asks_needs_the_decider_of_each"},
    ),
    "decider_shut_out": ("check_protection", {"test_the_decider_acts_on_items_others_own"}),
    "released_retitle": ("check_protection", {"test_released_work_keeps_its_title"}),
    "authority_edits": (
        "check_protection",
        {"test_an_answer_authority_makes_no_ordinary_edits"},
    ),
    "authority_edits_its_own": (
        "check_protection",
        {"test_an_answer_authority_makes_no_ordinary_edits"},
    ),
    "approval_retitle_in_revision": (
        "check_protection",
        {"test_a_revised_approval_keeps_its_title"},
    ),
    "earlier_yes_releases": (
        "check_protection",
        {"test_an_earlier_yes_releases_no_later_work"},
    ),
    "close_during_a_revision": ("check_protection", {"test_a_revision_protects_again"}),
    "reassign_resets_default": ("check_protection", {"test_handing_items_over_moves_no_say"}),
    "any_decider": ("check_asks", {"test_the_decider_is_a_person_the_ledger_knows"}),
    "reassign_moves_decider": ("check_protection", {"test_handing_items_over_moves_no_say"}),
    "reassign_revises": ("check_protection", {"test_handing_items_over_moves_no_say"}),
    "reassign_silent": ("check_items", {"test_an_agent_hands_an_item_over"}),
    "ready_lists_asks": (
        "check_views_feed or check_items",
        {
            "test_ready_and_waiting_split_an_owners_work",
            "test_an_agent_files_work_for_another_agent",
        },
    ),
    "approvals_are_work": ("check_views_feed", {"test_an_approval_is_never_ready"}),
    "approvals_lost": ("check_views_feed", {"test_an_approval_is_never_ready"}),
    "awaiting_by_owner": (
        "check_views_feed",
        {"test_awaiting_goes_by_the_decider", "test_failed_delivery_needs_followup"},
    ),
    "owners_steer_all": (
        "check_items or check_protection",
        {
            "test_owners_act_on_their_own_items",
            "test_the_decider_acts_on_items_others_own",
        },
    ),
    "causeless_receipts": (
        "check_answers or check_delivery",
        {
            "test_accepted_answer_writes_acceptance_and_receipt",
            "test_dispatcher_lists_and_records",
            "test_claim_returns_the_answer",
        },
    ),
    "events_without_item": (
        "check_items or check_views_feed",
        {"test_every_event_names_its_item"},
    ),
    "invented_event_type": (
        "check_views_feed",
        {"test_feed_carries_every_change_in_order"},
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


#: Wide enough that the CLI's error box never wraps a message holding a long temporary path.
WIDE = {"COLUMNS": "1000"}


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


@pytest.mark.parametrize(
    ("left_open", "value"),
    [("decisions_need_answers", True), ("first_revision", 40), ("authorities_own_nothing", True)],
)
def test_the_suite_accepts_what_the_contract_leaves_open(
    serve_ledger: Callable[..., Served], tmp_path: Path, left_open: str, value: object
) -> None:
    served = serve_ledger()
    setattr(served.ledger, left_open, value)
    code, report = _run(served, tmp_path)
    assert code == 0, _failed(report)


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
        app,
        ["ledger", "conformance", "--url", served.url, "--token-file", str(tmp_path / "none")],
        env=WIDE,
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
        env=WIDE,
    )
    assert low.exit_code != 0 and "at least 2" in low.output


def test_secrets_stay_out_of_reprs(tmp_path: Path) -> None:
    creds = tmp_path / "c.toml"
    creds.write_text(
        '[agent]\ntoken = "SENTINEL-TOKEN"\n[authority]\ntoken = "t"\nsigning_key = "'
        + "A" * 43
        + '"\n'
    )
    loaded = load_credentials(creds)
    text = repr(loaded)
    client = LedgerClient("http://127.0.0.1:9", "SENTINEL-TOKEN", 1.0)
    try:
        text += repr(client)
    finally:
        client.close()
    assert "SENTINEL" not in text and "AAAA" not in text


def test_no_credential_leaves_for_a_foreign_or_bad_discovery(
    serve_ledger: Callable[..., Served], monkeypatch: pytest.MonkeyPatch
) -> None:
    from niuu.ledger_api.conformance import harness as harness_module

    served = serve_ledger()
    creds = load_credentials(served.credentials)
    real_response, real_doc = harness_module.discover(served.url, 5)
    sent: list[str] = []
    monkeypatch.setattr(
        harness_module.LedgerClient, "call", lambda self, *a, **k: sent.append(a[0])
    )
    for doc, message in (
        (
            {**real_doc, "rest_base": "http://127.0.0.2:9/ledger-api/v1"},
            "not on the discovery origin",
        ),
        ({**real_doc, "version": "2.0"}, "not ledger-api/1"),
    ):
        monkeypatch.setattr(harness_module, "discover", lambda url, t, d=doc: (real_response, d))
        with pytest.raises(ConnectionError, match=message):
            harness_module.build_harness(
                url=served.url, credentials=creds, timeout_s=5, concurrency=2, require=()
            )
    assert sent == []
    assert isinstance(real_response, httpx.Response)


def test_skips_make_a_run_incomplete(serve_ledger: Callable[..., Served], tmp_path: Path) -> None:
    from niuu.ledger_api.conformance.runner import INCOMPLETE_EXIT

    sections = ("owner", "steward", "agent", "other_agent", "authority", "dispatcher")
    served = serve_ledger(sections=sections)
    code, report = _run(served, tmp_path, select="test_read_only_credential_cannot_write")
    assert code == INCOMPLETE_EXIT
    assert report["summary"] == {"skipped": 1}


def test_client_reads_newer_codes_and_hides_echoed_credentials() -> None:
    client = LedgerClient("http://127.0.0.1:9", "SECRET-TOKEN", 1.0)
    try:
        client._check(Reply("item_get", 418, {"ok": False, "code": "added_in_1_9", "error": "x"}))
        assert client.violations == []
        client._check(Reply("item_get", 200, {"ok": False, "code": "added_in_1_9", "error": "x"}))
        assert client.violations and "4xx or 5xx" in client.violations[0]
    finally:
        client.close()


def test_echoed_credential_is_redacted(serve_ledger: Callable[..., Served]) -> None:
    served = serve_ledger()
    client = LedgerClient(served.url + "/ledger-api/v1", "tok-agent", 5.0)
    try:
        # An item titled with the caller's own token makes the Ledger echo it back.
        reply = client.call(
            "item_create",
            {
                "request_id": "echo-1",
                "producer_key": "echo-1",
                "owner": "person:alex",
                "kind": "task",
                "title": "tok-agent",
                "reason": "n/a",
            },
        )
    finally:
        client.close()
    assert "tok-agent" not in json.dumps(reply.body)
    assert any("echoed the credential" in v for v in client.violations)


def test_escaped_echo_of_a_credential_is_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    client = LedgerClient("http://127.0.0.1:9", "tok-agent", 1.0)
    body = rb'{"ok": false, "code": "internal", "error": "bad tok\u002dagent", "tok\u002dagent": 1}'
    monkeypatch.setattr(client, "raw", lambda *a, **k: httpx.Response(500, content=body))
    try:
        reply = client.call("whoami")
    finally:
        client.close()
    assert "tok-agent" not in reply.describe() and reply.body["error"] == "bad [credential]"
    assert any("echoed the credential" in v for v in client.violations)


def test_a_ledger_that_keeps_no_pointers_can_conform(
    serve_ledger: Callable[..., Served], tmp_path: Path
) -> None:
    """Pointers are optional (discovery's pointer_schemes may be empty): nothing is skipped."""
    served = serve_ledger(pointer_schemes=())
    code, report = _run(served, tmp_path, select="check_evidence")
    assert code == 0, report["results"]
    assert report["summary"] == {"passed": len(report["results"])}


def test_checks_follow_pages(serve_ledger: Callable[..., Served], tmp_path: Path) -> None:
    """A Ledger with one row a page passes: no check reads only a view's first page."""
    served = serve_ledger()
    served.ledger.max_page = 1
    code, report = _run(served, tmp_path, select="waiting or feed or delivery or discovery")
    assert code == 0, _failed(report)


def test_races_on_a_slow_ledger_start_when_the_default_is_due(
    serve_ledger: Callable[..., Served], tmp_path: Path
) -> None:
    served = serve_ledger()
    served.ledger.delays = {"item_create": 0.8}
    code, report = _run(served, tmp_path, select="check_defaults and racing")
    assert code == 0, [r["detail"] for r in report["results"]]


def test_a_newer_minor_may_add_values(serve_ledger: Callable[..., Served], tmp_path: Path) -> None:
    """An extra event type fails a 1.0 Ledger and is an addition in one that declares 1.1."""
    served = serve_ledger(frozenset({"invented_event_type"}))
    served.ledger.version = "1.1"
    code, report = _run(served, tmp_path, select="check_views_feed")
    assert code == 0, _failed(report)


def test_session_bound_agents_read_but_do_not_run_the_suite(
    serve_ledger: Callable[..., Served], tmp_path: Path
) -> None:
    served = serve_ledger()
    served.ledger.credentials["tok-agent"].session = "S-1"
    code, report = _run(served, tmp_path, read_only=True)
    assert code == 0, _failed(report)
    code, report = _run(served, tmp_path, select="test_item_fields_and_revision")
    assert code != 0 and "bound to one session" in report["results"][0]["detail"]


def test_cycling_cursors_fail_instead_of_hanging() -> None:
    calls = itertools.count()

    def call(name: str, body: dict) -> Reply:
        n = next(calls)
        assert n < 20, "the reader never stopped"
        page = {"items": [], "events": [{"seq": n + 1}], "next": f"c{n % 2}"}
        return Reply(name, 200, {"ok": True, "result": page})

    party = SimpleNamespace(client=SimpleNamespace(call=call), principal="person:alex")
    ledger = SimpleNamespace(party=lambda _name: party, owner=party, agent=party)
    for read in (
        lambda: Harness.view_ids(ledger, "ready"),
        lambda: Harness.feed_from(ledger, "start"),
        lambda: Harness.feed_head(ledger),
    ):
        calls = itertools.count()
        with pytest.raises(AssertionError, match="did not advance"):
            read()


def _write(client: LedgerClient, call: str, **body: object) -> Reply:
    return client.call(call, {"request_id": f"r-{next(_REQUESTS)}", **body})


_REQUESTS = itertools.count(1)


def _asked(client: LedgerClient, **terms: object) -> tuple[dict, dict]:
    item = _write(
        client,
        "item_create",
        producer_key=f"k-{next(_REQUESTS)}",
        owner="person:alex",
        kind="decision",
        title="Asked",
        reason="n/a",
    ).result["item"]
    ask = _write(client, "ask_open", item_id=item["item_id"], terms=_terms(**terms)).result["ask"]
    return item, ask


def _terms(**over: object) -> dict:
    option = {"id": "yes", "label": "Yes", "next_step": "ships"}
    return {"question": "Q?", "options": [option], "select": "one", "text": "none", **over}


def test_reference_revises_whole_or_not_at_all(serve_ledger: Callable[..., Served]) -> None:
    """Terms the reference accepts are written whole; terms it cannot date change nothing."""
    served = serve_ledger()
    client = LedgerClient(served.url + "/ledger-api/v1", "tok-agent", 5.0)
    try:
        _, ask = _asked(client)
        never = {"option": "yes", "after": "P500000W", "terms": "t"}
        reply = _write(
            client, "ask_revise", ask_id=ask["ask_id"], if_revision=1, terms=_terms(default=never)
        )
        assert reply.code == "validation_failed", reply.describe()
        assert client.call("ask_get", {"ask_id": ask["ask_id"]}).result["ask"] == ask
        lower = {"option": "yes", "at": "2030-01-01t00:00:00z", "terms": "t"}
        revised = _write(
            client, "ask_revise", ask_id=ask["ask_id"], if_revision=1, terms=_terms(default=lower)
        ).result["ask"]
        assert revised["revision"] == 2 and revised["terms"]["default"] == lower
    finally:
        client.close()


def test_reference_revises_for_what_the_decider_is_shown(
    serve_ledger: Callable[..., Served],
) -> None:
    """A dependent's title is shown (new revision); its body is not (the same card stays valid)."""
    served = serve_ledger()
    client = LedgerClient(served.url + "/ledger-api/v1", "tok-agent", 5.0)
    try:
        item, ask = _asked(client)
        task, _ = _asked(client)
        condition = {"ask_id": ask["ask_id"], "options": ["yes"]}
        ends = {"from": task["item_id"], "to": item["item_id"]}
        _write(client, "edge_add", condition=condition, **ends).result
        for change, revision in (({"body": "progress"}, 2), ({"title": "Renamed"}, 3)):
            current = client.call("item_get", {"item_id": task["item_id"]}).result["item"]
            _write(
                client,
                "item_update",
                item_id=task["item_id"],
                if_revision=current["revision"],
                **change,
            ).result
            now = client.call("ask_get", {"ask_id": ask["ask_id"]}).result["ask"]
            assert now["revision"] == revision, change
    finally:
        client.close()


@pytest.mark.parametrize("kind", ["decision", "approval"])
def test_an_edge_from_before_the_rule_is_never_met(
    serve_ledger: Callable[..., Served], kind: str
) -> None:
    """Closing a decision meets no plain edge a Ledger still holds, whichever came first."""
    served = serve_ledger()
    client = LedgerClient(served.url + "/ledger-api/v1", "tok-agent", 5.0)
    try:
        for already_done in (False, True):
            ids = []
            for of_kind in (kind, "task"):
                new = {"kind": of_kind, "title": "T", "reason": "n/a", "owner": "person:alex"}
                key = f"old-{kind}-{already_done}-{of_kind}"
                made = _write(client, "item_create", producer_key=key, **new)
                ids.append(made.result["item"]["item_id"])
            decision, task = ids
            edges = served.ledger.s.edges
            if not already_done:
                edges[(task, decision)] = Edge(task, decision, None)
            assert _write(client, "item_close", item_id=decision, state="done").ok
            edges.setdefault((task, decision), Edge(task, decision, None))
            now = client.call("item_get", {"item_id": task}).result["item"]
            assert now["ready"] is False
            assert [e["state"] for e in now["depends_on"]] == ["pending"]
            again = _write(client, "edge_add", **{"from": task, "to": decision})
            assert again.code == "conditional_edge_required", again.describe()
    finally:
        client.close()


def test_an_ask_on_work_from_before_the_rule(serve_ledger: Callable[..., Served]) -> None:
    """A task that carries an ask since before stays readable with it, and its asker may end it; it
    is neither answered nor asked again, and no second one takes its place."""
    served = serve_ledger()
    key = Ed25519PrivateKey.generate()
    served.ledger.authorities["authority:forge"] = key.public_key()
    client = LedgerClient(served.url + "/ledger-api/v1", "tok-agent", 5.0)
    try:
        new = {"kind": "decision", "title": "T", "reason": "n/a", "owner": "person:alex"}
        made = _write(client, "item_create", producer_key="old-asked-task", **new)
        item_id = made.result["item"]["item_id"]
        ask = _write(client, "ask_open", item_id=item_id, terms=_terms()).result["ask"]
        served.ledger.s.items[item_id]["kind"] = "task"
        first = {**new, "kind": "task"}
        before = _write(client, "item_create", producer_key="first", **first).result["item"]
        # It waits as well: that isn't what the answer is refused for.
        ends = {"from": item_id, "to": before["item_id"]}
        assert _write(client, "edge_add", **ends).ok
        ask = client.call("ask_get", {"ask_id": ask["ask_id"]}).result["ask"]
        said = build_statement(
            authority="authority:forge", ask=ask, options=["yes"], request_id="r-old-answer"
        )
        signed = {"statement": said, "signature": sign_statement(said, key)}
        authority = LedgerClient(served.url + "/ledger-api/v1", "tok-authority", 5.0)
        try:
            told = authority.call("answer", {"request_id": "r-old-answer", **signed})
        finally:
            authority.close()
        assert told.code == "answer_invalid", told.describe()
        assert "work takes no answer" in told.describe()
        revised = {"ask_id": ask["ask_id"], "if_revision": ask["revision"]}
        reply = _write(client, "ask_revise", terms=_terms(), **revised)
        assert reply.code == "validation_failed", reply.describe()
        for state in ("open", "withdrawn"):
            read = client.call("item_get", {"item_id": item_id}).result
            assert read["item"]["kind"] == "task" and read["ask"]["ask_id"] == ask["ask_id"]
            again = _write(client, "ask_open", item_id=item_id, terms=_terms())
            assert again.code == "validation_failed", again.describe()
            assert read["ask"]["state"] == state
            if state == "open":
                assert _write(client, "ask_withdraw", ask_id=ask["ask_id"]).ok
        kept = client.call("ask_get", {"ask_id": ask["ask_id"]}).result["ask"]
        assert (kept["state"], kept["digest"]) == ("withdrawn", ask["digest"])
    finally:
        client.close()


def test_reference_binds_sessions(serve_ledger: Callable[..., Served]) -> None:
    """A credential bound to a session claims and acknowledges only as that session."""
    served = serve_ledger()
    served.ledger.credentials["tok-agent"].session = "S-1"
    client = LedgerClient(served.url + "/ledger-api/v1", "tok-agent", 5.0)
    try:
        for call, more in (("delivery_claim", {}), ("delivery_ack", {"outcome": "done"})):
            other = _write(client, call, receipt_id="R-none", session="S-2", **more)
            assert other.code == "forbidden", other.describe()
            own = _write(client, call, receipt_id="R-none", session="S-1", **more)
            assert own.code == "not_found", own.describe()
    finally:
        client.close()


def test_an_agent_role_never_decides() -> None:
    """Whatever roles a credential adds up to, and whatever an ask's decider field says."""
    ledger = ReferenceLedger(tenant="home", credentials={}, authorities={})
    for roles, may in (
        (("owner",), True),
        (("steward",), True),
        (("agent",), False),
        (("owner", "agent"), False),
        (("steward", "agent"), False),
    ):
        for principal in ("person:alex", "agent:steve"):
            asks = [{"decider": principal}]
            assert ledger._decides(Credential(principal, roles), asks) is may, roles
            assert not ledger._decides(Credential("person:other", roles), asks)


def test_several_asks_need_the_decider_of_each() -> None:
    ledger = ReferenceLedger(tenant="home", credentials={}, authorities={})
    alex = Credential("person:alex", ("owner",))
    asks = [{"decider": "person:alex"}, {"decider": "person:blake"}]
    assert ledger._decides(alex, asks[:1]) and not ledger._decides(alex, asks)
    assert ledger._decides(Credential("authority:forge", ("answer_authority",)), asks)


def test_a_tenant_without_a_default_decider(
    serve_ledger: Callable[..., Served], tmp_path: Path
) -> None:
    """whoami then shows none, and an ask that names nobody is refused."""
    served = serve_ledger()
    served.ledger.default_decider = None
    code, report = _run(served, tmp_path, select="check_asks")
    assert code == 0, _failed(report)
    client = LedgerClient(served.url + "/ledger-api/v1", "tok-agent", 5.0)
    try:
        assert "default_decider" not in client.call("whoami").result
        with pytest.raises(LedgerCallError, match="validation_failed"):
            _asked(client)
    finally:
        client.close()


def test_a_later_term_is_under_the_digest(serve_ledger: Callable[..., Served]) -> None:
    """A 1.0 reader recomputes the digest over a term it does not know, and sees that it is one."""
    served = serve_ledger()
    served.ledger.version, served.ledger.later_terms = "1.1", ("audience",)
    client = LedgerClient(served.url + "/ledger-api/v1", "tok-agent", 5.0)
    try:
        _, ask = _asked(client, audience="the whole team")
        assert client.violations == []
    finally:
        client.close()
    assert ask["terms"] == _terms(audience="the whole team")
    assert Harness.digest_of(ask) == ask["digest"]
    assert terms_digest({**ask, "terms": _terms()}) != ask["digest"]
    assert contract.schema_errors("AskTerms", ask["terms"]) != []


def test_declared_protection_is_skipped_never_passed(
    serve_ledger: Callable[..., Served], tmp_path: Path
) -> None:
    """protects.item_update: the checks that need an agent's update are skipped, no other one."""
    from niuu.ledger_api.conformance.runner import INCOMPLETE_EXIT

    served = serve_ledger()
    served.ledger.protects = ("item_update",)
    code, report = _run(served, tmp_path, select="check_items or check_protection or discovery")
    assert code == INCOMPLETE_EXIT, _failed(report)
    skipped = {r["id"].split("::")[-1]: r for r in report["results"] if r["outcome"] == "skipped"}
    assert "test_item_fields_and_revision" in skipped
    assert "test_only_titles_of_dependents_are_protected" in skipped
    assert all("as discovery declares] item_update" in r["detail"] for r in skipped.values())
    assert "test_agents_cannot_retitle_dependents_of_an_answer" not in skipped
    assert "test_cycle_is_refused" not in skipped


def test_declared_protection_hides_no_defect(
    serve_ledger: Callable[..., Served], tmp_path: Path
) -> None:
    """item_close is declared and refused in the same check: the open edge_remove still fails it."""
    served = serve_ledger(frozenset({"withdraw_unprotects"}))
    served.ledger.protects = ("item_close",)
    code, report = _run(served, tmp_path, select="test_withdrawal_blocks_and_stays_protected")
    assert code == 1 and [r["outcome"] for r in report["results"]] == ["failed"]


def test_later_calls_may_be_declared_protected(
    serve_ledger: Callable[..., Served], tmp_path: Path
) -> None:
    served = serve_ledger()
    select = "test_discovery_document_matches_the_contract"
    for version, call, wanted in (
        ("1.0", "item_update", 0),
        ("1.0", "document_update", 1),
        ("1.1", "document_update", 0),
        ("1.1", "item_get", 1),
    ):
        served.ledger.version, served.ledger.protects = version, (call,)
        assert _run(served, tmp_path, select=select)[0] == wanted, (version, call)


def test_undeclared_protection_fails(serve_ledger: Callable[..., Served], tmp_path: Path) -> None:
    served = serve_ledger(frozenset({"undeclared_protection"}))
    code, report = _run(served, tmp_path, select="test_item_fields_and_revision")
    assert code != 0 and _failed(report) == {"test_item_fields_and_revision"}


def test_reference_scope_leaves_out_what_it_does_not_hold(
    serve_ledger: Callable[..., Served],
) -> None:
    """Outside a credential's scope: not_found by id, and absent from views, lists and the feed."""
    served = serve_ledger()
    client = LedgerClient(served.url + "/ledger-api/v1", "tok-agent", 5.0)
    try:
        item, ask = _asked(client)
        reads = (("item_get", {"item_id": item["item_id"]}), ("ask_get", {"ask_id": ask["ask_id"]}))
        view = {"name": "awaiting_decider", "principal": "person:alex"}
        served.ledger.s.receipts["R-1"] = {
            "receipt_id": "R-1",
            "cause": "answer",
            "item_id": item["item_id"],
            "ask_id": ask["ask_id"],
            "ask_revision": 1,
            "acceptance_id": "C-1",
            "recipient": "agent:steve",
            "state": "sent",
            "updated_at": "2026-12-24T10:00:00Z",
        }
        assert client.call("delivery_list").result["receipts"]
        assert all(client.call(*read).ok for read in reads)
        assert client.call("view", view).result["items"] and client.call("feed").result["events"]
        served.ledger.credentials["tok-agent"].scope = frozenset({"person:nobody"})
        assert [client.call(*read).code for read in reads] == ["not_found", "not_found"]
        assert client.call("view", view).result["items"] == []
        assert client.call("feed").result["events"] == []
        assert client.call("delivery_list").result["receipts"] == []
        # In scope as the item's owner, or as the decider of its ask.
        served.ledger.s.items[item["item_id"]]["owner"] = "agent:data"
        for principal in ("agent:data", "person:alex"):
            served.ledger.credentials["tok-agent"].scope = frozenset({principal})
            assert all(client.call(*read).ok for read in reads), principal
        assert client.violations == []
    finally:
        client.close()


def test_reference_scope_follows_a_hand_over(serve_ledger: Callable[..., Served]) -> None:
    """An item leaving the scope is not_found, by its producer key too, and the feed's cursor
    skips nothing of what stays."""
    served = serve_ledger()
    mine = LedgerClient(served.url + "/ledger-api/v1", "tok-agent", 5.0)
    other = LedgerClient(served.url + "/ledger-api/v1", "tok-other", 5.0)
    served.ledger.credentials["tok-agent"].scope = frozenset({"agent:steve"})
    try:
        body = {"owner": "agent:steve", "kind": "task", "title": "T", "reason": "n/a"}
        gone, kept = (
            _write(mine, "item_create", producer_key=key, **body).result["item"]
            for key in ("scope-gone", "scope-kept")
        )
        cursor = mine.call("feed").result["next"]
        moved = _write(
            other,
            "item_update",
            item_id=gone["item_id"],
            if_revision=1,
            owner="agent:data",
            body="private",
        )
        assert moved.ok, moved.describe()
        update = {"item_id": kept["item_id"], "if_revision": 1, "body": "news"}
        assert _write(mine, "item_update", **update).ok
        events = mine.call("feed", {"after": cursor}).result["events"]
        assert [(e["type"], e["item_id"]) for e in events] == [("item.updated", kept["item_id"])]
        for sent in (body, {**body, "title": "Other"}):
            again = _write(mine, "item_create", producer_key="scope-gone", **sent)
            assert again.code == "not_found", again.describe()
            assert "private" not in again.describe() and gone["item_id"] not in again.describe()
        assert mine.violations == []
    finally:
        mine.close()
        other.close()


def test_an_old_item_shows_no_reason(serve_ledger: Callable[..., Served]) -> None:
    """An item from before reasons were asked for has none, and nothing fills it in."""
    served = serve_ledger()
    client = LedgerClient(served.url + "/ledger-api/v1", "tok-agent", 5.0, exact=True)
    try:
        item, _ = _asked(client)
        del served.ledger.s.items[item["item_id"]]["reason"]
        update = {"item_id": item["item_id"], "if_revision": 2, "body": "news", "owner": "agent:x"}
        assert "reason" not in _write(client, "item_update", **update).result["item"]
        assert "reason" not in client.call("item_get", {"item_id": item["item_id"]}).result["item"]
        old = "x" * 2000
        served.ledger.s.items[item["item_id"]]["reason"] = old
        assert client.call("item_get", {"item_id": item["item_id"]}).result["item"]["reason"] == old
        assert client.violations == []
    finally:
        client.close()


@pytest.mark.parametrize("principal", ["agent:forge", "session:s-1"])
def test_no_agent_or_session_is_an_authority(
    serve_ledger: Callable[..., Served], tmp_path: Path, principal: str
) -> None:
    """The suite and Forge's start check refuse such a credential, whatever its other roles."""
    from niuu.ledger_api.startcheck import LedgerStartCheckError, check_ledger

    served = serve_ledger()
    served.ledger.credentials["tok-authority"].principal = principal
    code, report = _run(served, tmp_path, select="test_every_credential_resolves_to_its_role")
    assert code == 1 and principal in report["results"][0]["detail"]
    with pytest.raises(LedgerStartCheckError, match="answer_authority"):
        check_ledger(url=served.url, token="tok-authority", principal="person:alex", timeout_s=5)


def test_start_check_reads_past_a_later_event(serve_ledger: Callable[..., Served]) -> None:
    """niuu's own reader takes an event about something else than an item, from a later minor."""
    from niuu.ledger_api.startcheck import check_ledger

    served = serve_ledger()
    served.ledger.version = "1.1"
    served.ledger.s.events.append(
        {"seq": 1, "at": "2026-12-24T10:00:00Z", "type": "project.created", "project_id": "P-1"}
    )
    check_ledger(url=served.url, token="tok-authority", principal="person:alex", timeout_s=5)
