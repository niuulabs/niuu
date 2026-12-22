"""The contract files agree with each other and the generated files are current."""

from __future__ import annotations

import json

import pytest
from jsonschema import Draft202012Validator

from niuu.ledger_api import contract, generate


def test_schema_file_is_a_valid_schema() -> None:
    Draft202012Validator.check_schema(contract.schema_document())


def test_every_call_has_schemas_and_known_errors() -> None:
    defs = contract.schema_document()["$defs"]
    errors = contract.errors()
    names = [c.name for c in contract.calls()]
    assert len(names) == len(set(names))
    for c in contract.calls():
        assert f"{c.name}.input" in defs and f"{c.name}.output" in defs
        assert set(c.errors) <= set(errors), c.name
        assert set(c.roles) <= {"owner", "agent", "answer_authority", "dispatcher"}
    call_defs = {d.rsplit(".", 1)[0] for d in defs if d.endswith((".input", ".output"))}
    assert call_defs == set(names)


def test_allowed_errors() -> None:
    assert "forbidden" in contract.allowed_errors("answer")
    assert "forbidden" not in contract.allowed_errors("feed")
    assert "validation_failed" in contract.allowed_errors("whoami")


def test_outputs_are_read_leniently() -> None:
    discovery = {
        "api": "ledger-api",
        "version": "1.3",
        "implementation": {"name": "x", "version": "1"},
        "rest_base": "/r",
        "sign_in": {"scheme": "bearer"},
        "capabilities": [],
        "kinds": ["task"],
        "limits": {"max_options": 8, "max_evidence_bytes": 1, "max_page": 1},
        "evidence": {"pointer_schemes": []},
        "added_in_1_3": True,
    }
    assert contract.schema_errors("Discovery", discovery, lenient=True) == []
    assert contract.schema_errors("Discovery", discovery) != []


def test_agents_get_no_answer_tools() -> None:
    tools = {t["call"] for t in generate.mcp_tools()["tools"]}
    assert not tools & {"answer", "default_permit", "delivery_record"}
    assert "ask_open" in tools


def test_generated_files_are_current() -> None:
    assert generate.stale_files(contract.contract_dir()) == []
    assert generate.main(["--check"]) == 0


def test_generate_check_reports_stale(tmp_path, capsys) -> None:
    out = ["--dir", str(tmp_path)]
    assert generate.main(["--check", *out]) == 1
    assert "out of date" in capsys.readouterr().err
    assert generate.main(out) == 0
    assert generate.main(["--check", *out]) == 0
    assert json.loads((tmp_path / "openapi.json").read_text())["openapi"] == "3.1.0"


def test_error_statuses_are_http() -> None:
    for code, spec in contract.errors().items():
        assert 400 <= spec["status"] <= 599, code


def test_lookups() -> None:
    assert contract.call("answer").roles == ("answer_authority",)
    with pytest.raises(KeyError):
        contract.call("nope")
    with pytest.raises(KeyError):
        contract.validator("Nope")
    assert contract.schema_errors("Principal", "person:alex") == []
    assert contract.schema_errors("Principal", "nobody") != []


def test_missing_contract_is_fatal(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(contract, "_PACKAGED", tmp_path / "a")
    monkeypatch.setattr(contract, "_SOURCE", tmp_path / "b")
    with pytest.raises(contract.ContractNotFoundError):
        contract.contract_dir()


def test_timestamps_are_rfc3339() -> None:
    assert contract.schema_errors("Timestamp", "2026-12-24T10:00:00.5+01:00") == []
    for bad in ("2026-12-24 10:00:00Z", "2026-12-24T10:00:00", "2026-02-30T10:00:00Z"):
        assert contract.schema_errors("Timestamp", bad) != [], bad
