"""The agent registry file (LEX-3052): who titles a StandBy slide."""

from __future__ import annotations

import json
import os

import pytest

from volundr.adapters.outbound.json_agent_directory import JsonAgentDirectory, parse_agents


def _write(path, agents) -> None:
    path.write_text(json.dumps({"version": 1, "agents": agents}))


def _touch(path) -> None:
    """Move the modification time on, as a later write would."""
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))


STEVE = {
    "handle": "steve",
    "displayName": "Steve",
    "session": "lexi-coordinator",
    "host": "thor",
    "role": "Lexi Flight lead",
    "aliases": ["Steve", "lexi-coordinator"],
    "icon": "lexi.ios-developer",
}
GRACE = {"handle": "grace", "aliases": ["Grace"], "session": "hc"}


class TestDirectory:
    def test_finds_an_agent_by_its_session_on_its_host(self, tmp_path):
        path = tmp_path / "agents.json"
        _write(path, [STEVE, GRACE])
        directory = JsonAgentDirectory(str(path))

        steve = directory.lookup("lexi-coordinator", ("thor", "Thor"))
        assert (steve.agent_id, steve.display_name, steve.host) == ("steve", "Steve", "thor")
        assert steve.aliases == ("Steve", "lexi-coordinator")
        assert directory.lookup("lexi-coordinator", ("Thor",)).agent_id == "steve"
        # A host-less entry matches any node; first alias without a display name.
        assert directory.lookup("hc", ("horde-7",)).display_name == "Grace"
        assert directory.lookup("lex-3052-worker", ("thor",)) is None

    def test_a_same_named_session_on_another_node_is_not_the_agent(self, tmp_path):
        path = tmp_path / "agents.json"
        _write(path, [STEVE])
        directory = JsonAgentDirectory(str(path))
        assert directory.lookup("lexi-coordinator", ("horde-7", "Horde 7")) is None
        assert directory.lookup("lexi-coordinator") is None  # node unknown
        # Every node's agents stay visible, for the privacy rules.
        assert [agent.agent_id for agent in directory.agents("lexi-coordinator")] == ["steve"]

    def test_reads_the_file_again_when_it_changes(self, tmp_path):
        path = tmp_path / "agents.json"
        _write(path, [STEVE])
        directory = JsonAgentDirectory(str(path))
        assert directory.lookup("hc") is None

        _write(path, [STEVE, {"handle": "grace", "displayName": "Grace", "session": "hc"}])
        _touch(path)
        assert directory.lookup("hc").display_name == "Grace"

    def test_a_file_that_goes_bad_keeps_the_last_good_registry(self, tmp_path, caplog):
        path = tmp_path / "agents.json"
        _write(path, [STEVE])
        directory = JsonAgentDirectory(str(path))
        path.write_text("{not json")
        _touch(path)
        with caplog.at_level("ERROR"):
            for _ in range(3):
                assert directory.lookup("lexi-coordinator", ("thor",)).agent_id == "steve"
        assert caplog.text.count("could not be reloaded") == 1  # once per change
        health = directory.health()
        assert health["reload_failures"] == 1 and "JSONDecodeError" in health["last_error"]

        _write(path, [STEVE, GRACE])
        _touch(path)
        assert directory.lookup("hc").agent_id == "grace"  # fixed: read again

    def test_a_deleted_file_keeps_the_last_good_registry(self, tmp_path, caplog):
        path = tmp_path / "agents.json"
        _write(path, [STEVE])
        directory = JsonAgentDirectory(str(path))
        path.rename(tmp_path / "moved.json")
        with caplog.at_level("ERROR"):
            assert directory.lookup("lexi-coordinator", ("thor",)).agent_id == "steve"
            assert directory.lookup("lexi-coordinator", ("thor",)).agent_id == "steve"
        assert caplog.text.count("could not be reloaded") == 1
        assert directory.health()["reload_failures"] == 1

    def test_a_bad_hand_edit_refuses_the_whole_change(self, tmp_path, caplog):
        path = tmp_path / "agents.json"
        _write(path, [STEVE])
        directory = JsonAgentDirectory(str(path))
        _write(path, [STEVE, GRACE, {"handle": "no-session", "displayName": "X"}])
        _touch(path)
        with caplog.at_level("ERROR"):
            assert directory.lookup("hc") is None  # Grace's new entry is not taken either.
            assert directory.lookup("lexi-coordinator", ("thor",)).agent_id == "steve"
        assert "agents[2] needs handle, session" in caplog.text
        assert caplog.text.count("could not be reloaded") == 1
        assert directory.health()["reload_failures"] == 1

    def test_an_excluded_agent_whose_entry_breaks_stays_registered(self, tmp_path):
        """LEX-3052 r2 item 1: a malformed entry (``aliases`` a string) must not drop
        the agent from the registry the privacy rules read."""
        personal = {
            "handle": "dream",
            "displayName": "Dream",
            "session": "dream",
            "role": "personal",
        }
        path = tmp_path / "agents.json"
        _write(path, [STEVE, personal])
        directory = JsonAgentDirectory(str(path))
        _write(path, [STEVE, {**personal, "aliases": "Dream"}])
        _touch(path)
        assert [agent.agent_id for agent in directory.agents("dream")] == ["dream"]
        assert directory.lookup("dream").role == "personal"

        _write(path, [STEVE, {**personal, "aliases": ["Dream"]}])
        _touch(path)
        assert directory.lookup("dream").aliases == ("Dream",)  # Fixed: taken again.
        assert directory.health()["last_error"] == ""

    def test_at_startup_a_bad_registry_is_fatal(self, tmp_path):
        path = tmp_path / "agents.json"
        with pytest.raises(ValueError, match="cannot be read"):
            JsonAgentDirectory(str(path))
        _write(path, [STEVE, {"handle": "x"}])
        with pytest.raises(ValueError, match="needs handle, session"):
            JsonAgentDirectory(str(path))

    def test_an_empty_path_is_refused(self):
        with pytest.raises(ValueError, match="agent_directory.path is empty"):
            JsonAgentDirectory(" ")


class TestParse:
    @pytest.mark.parametrize("data", [[], {"agents": {}}])
    def test_a_registry_without_an_agents_list_raises(self, data):
        with pytest.raises(ValueError, match="no 'agents' list"):
            parse_agents(data, source="agents.json")

    @pytest.mark.parametrize(
        ("entry", "message"),
        [
            ("x", "not an object"),
            ({"handle": "a", "session": "s", "aliases": "A"}, "aliases is not a list"),
            ({"handle": "a", "session": "s"}, "needs handle, session"),
            ({"handle": "a", "displayName": "A"}, "needs handle, session"),
        ],
    )
    def test_a_malformed_entry_is_left_out_and_named(self, entry, message):
        agents, problems = parse_agents({"agents": [STEVE, entry]}, source="agents.json")
        assert list(agents) == ["lexi-coordinator"]
        assert len(problems) == 1 and message in problems[0]

    def test_two_agents_on_one_session_and_host_keep_the_first(self):
        twice = [STEVE, {**STEVE, "handle": "steve-2"}]
        agents, problems = parse_agents({"agents": twice}, source="agents.json")
        assert [agent.agent_id for agent in agents["lexi-coordinator"]] == ["steve"]
        assert "belongs to both 'steve' and 'steve-2'" in problems[0]

    def test_the_same_session_on_two_hosts_is_two_agents(self):
        other = {**STEVE, "handle": "horde-steve", "host": "horde-7"}
        anywhere = {**STEVE, "handle": "any-steve", "host": ""}
        agents, problems = parse_agents({"agents": [anywhere, STEVE, other]}, source="agents.json")
        assert problems == []
        # Host-specific entries come first, the host-less one last.
        assert [agent.agent_id for agent in agents["lexi-coordinator"]] == [
            "steve",
            "horde-steve",
            "any-steve",
        ]
