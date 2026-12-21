"""Forge's pytest-free start check against the reference Ledger."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from niuu.ledger_api.startcheck import LedgerStartCheckError, check_ledger
from tests.test_niuu.ledger_api.conftest import TOKENS, Served


def test_start_check_passes_and_writes_nothing(serve_ledger: Callable[..., Served]) -> None:
    served = serve_ledger()
    result = check_ledger(
        url=served.url, token=TOKENS["authority"][0], owner="person:alex", timeout_s=5
    )
    assert result.version == "1.0" and result.principal == "authority:forge"
    assert "answer_authority" in result.roles
    assert served.ledger.s.items == {} and served.ledger.s.events == []


def test_start_check_refuses(serve_ledger: Callable[..., Served]) -> None:
    served = serve_ledger()
    with pytest.raises(LedgerStartCheckError, match="whoami refused"):
        check_ledger(url=served.url, token="nope", owner="person:alex", timeout_s=5)
    with pytest.raises(LedgerStartCheckError, match="view ready failed"):
        check_ledger(url=served.url, token=TOKENS["owner"][0], owner="person:blake", timeout_s=5)
    with pytest.raises(LedgerStartCheckError, match="no ledger-api discovery"):
        check_ledger(url=served.url + "/elsewhere", token="t", owner="person:alex", timeout_s=5)
