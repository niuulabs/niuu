"""A run's members, as the workflow snapshot gives them."""

from __future__ import annotations

import pytest

from ting.domain.run_members import RunMemberError, member_mcp_servers, member_topics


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
