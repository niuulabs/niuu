"""A run's members, as the workflow snapshot gives them."""

from __future__ import annotations

import pytest

from ting.domain.run_members import (
    RunMemberError,
    member_definition,
    member_effort,
    member_mcp_servers,
    member_topics,
)


def _snapshot(*stages: list[dict]) -> dict:
    return {
        "graph": {
            "nodes": [
                {"id": f"stage-{i}", "kind": "stage", "stageMembers": members}
                for i, members in enumerate(stages)
            ]
        }
    }


def test_a_members_topics_are_every_topic_its_stages_route_to_it() -> None:
    snapshot = _snapshot(
        [
            {
                "personaId": "coder",
                "consumesEventTypes": ["code.requested", "review.changes_requested"],
            }
        ],
        [{"personaId": "reviewer", "consumesEventTypes": ["code.changed"]}],
        [{"personaId": "coder", "consumesEventTypes": ["merge.approved", "code.requested"]}],
    )

    assert member_topics(snapshot, "coder") == (
        "code.requested",
        "merge.approved",
        "review.changes_requested",
    )
    assert member_topics(snapshot, "reviewer") == ("code.changed",)


def test_the_snake_case_spelling_counts_and_a_member_with_none_has_none() -> None:
    snapshot = _snapshot(
        [{"personaId": "auditor", "consumes_event_types": [" code.changed ", ""]}],
        [{"personaId": "scribe"}],
    )

    assert member_topics(snapshot, "auditor") == ("code.changed",)
    assert member_topics(snapshot, "scribe") == ()


def test_a_members_mcp_servers_are_the_ones_its_stages_name() -> None:
    snapshot = _snapshot(
        [{"personaId": "coder", "mcpServers": ["example-mcp", "another-mcp", "example-mcp"]}],
        [{"personaId": "coder"}],
        [{"personaId": "coder", "mcp_servers": ["another-mcp", "example-mcp"]}],
        [{"personaId": "reviewer", "mcpServers": []}],
        [{"personaId": "scribe"}],
    )

    assert member_mcp_servers(snapshot, "coder") == ("example-mcp", "another-mcp")
    assert member_mcp_servers(snapshot, "reviewer") == ()
    assert member_mcp_servers(snapshot, "scribe") == ()


def test_a_member_given_different_mcp_servers_by_two_stages_is_refused() -> None:
    snapshot = _snapshot(
        [{"personaId": "coder", "mcpServers": ["example-mcp"]}],
        [{"personaId": "coder", "mcp_servers": ["another-mcp"]}],
    )

    with pytest.raises(RunMemberError, match="different mcpServers"):
        member_mcp_servers(snapshot, "coder")


@pytest.mark.parametrize("value", ["example-mcp", [""], ["example-mcp", 3], {"a": "b"}])
def test_mcp_servers_that_are_not_a_list_of_names_are_refused(value: object) -> None:
    snapshot = _snapshot([{"personaId": "coder", "mcpServers": value}])

    with pytest.raises(RunMemberError, match="list of MCP server names"):
        member_mcp_servers(snapshot, "coder")


def test_a_members_effort_is_the_one_its_stages_set_in_either_spelling() -> None:
    snapshot = _snapshot(
        [{"personaId": "coder", "effort": " high "}],
        [{"personaId": "coder"}],
        [{"personaId": "coder", "reasoningEffort": "high"}],
        [{"personaId": "reviewer", "reasoningEffort": "low"}],
        [{"personaId": "scribe"}],
    )

    assert member_effort(snapshot, "coder") == "high"
    assert member_effort(snapshot, "reviewer") == "low"
    assert member_effort(snapshot, "scribe") == ""


def test_a_member_given_different_efforts_by_two_stages_is_refused() -> None:
    snapshot = _snapshot(
        [{"personaId": "coder", "effort": "high"}],
        [{"personaId": "coder", "reasoningEffort": "low"}],
    )

    with pytest.raises(RunMemberError, match="different effort values"):
        member_effort(snapshot, "coder")


@pytest.mark.parametrize("value", ["", "  ", 3, ["high"], {"a": "b"}])
def test_an_effort_that_is_not_a_non_empty_string_is_refused(value: object) -> None:
    snapshot = _snapshot([{"personaId": "coder", "effort": value}])

    with pytest.raises(RunMemberError, match="effort must be a reasoning effort level"):
        member_effort(snapshot, "coder")


def test_a_members_definition_is_the_one_its_stages_set() -> None:
    snapshot = _snapshot(
        [{"personaId": "coder", "definition": "skuldCodex"}],
        [{"personaId": "coder"}],
        [{"personaId": "coder", "definition": "skuldCodex"}],
        [{"personaId": "scribe"}],
    )

    assert member_definition(snapshot, "coder") == "skuldCodex"
    assert member_definition(snapshot, "scribe") == ""


def test_a_member_given_different_definitions_by_two_stages_is_refused() -> None:
    snapshot = _snapshot(
        [{"personaId": "coder", "definition": "skuldClaude"}],
        [{"personaId": "coder", "definition": "skuldCodex"}],
    )

    with pytest.raises(RunMemberError, match="different definition values"):
        member_definition(snapshot, "coder")


@pytest.mark.parametrize("value", ["", " ", 3, ["skuldClaude"]])
def test_a_definition_that_is_not_a_non_empty_string_is_refused(value: object) -> None:
    snapshot = _snapshot([{"personaId": "coder", "definition": value}])

    with pytest.raises(RunMemberError, match="definition must be a session definition key"):
        member_definition(snapshot, "coder")


def test_a_definition_longer_than_forge_takes_is_refused() -> None:
    snapshot = _snapshot([{"personaId": "coder", "definition": "d" * 101}])

    with pytest.raises(RunMemberError, match="101 characters; Forge takes at most 100"):
        member_definition(snapshot, "coder")
