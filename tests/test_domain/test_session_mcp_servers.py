"""A session's MCP servers, asked for by catalogue name."""

from __future__ import annotations

import asyncio
from urllib.parse import unquote

import pytest
from pydantic import ValidationError

from tests.conftest import InMemorySessionRepository, MockPodManager
from volundr.adapters.inbound.rest_launch_specs import LaunchSpecCreate, LaunchSpecUpdate
from volundr.adapters.outbound.config_mcp_servers import ConfigMCPServerProvider
from volundr.adapters.outbound.contributors.prompt import PromptContributor
from volundr.adapters.outbound.contributors.session_mcp import SessionMCPContributor
from volundr.config import MCPServerEntry
from volundr.domain.models import GitSource, Session
from volundr.domain.services.session import SessionService
from volundr.domain.services.session_mcp_servers import (
    SESSION_ID_HEADER,
    SESSION_NAME_HEADER,
    MCPServerHostError,
    UnknownMCPServerError,
    catalogue_entries,
    catalogue_servers,
    default_servers,
    requested_mcp_servers,
    token_file,
    with_server_host_tags,
    with_server_instructions,
    with_session_headers,
)

PROGRAM = {
    "version": "0.46.0",
    "platforms": {
        "linux-x86_64": {
            "url": "https://downloads.example/cad.tar.gz",
            "sha256": "0" * 64,
            "command": "bin/cad",
        }
    },
}


def provider() -> ConfigMCPServerProvider:
    return ConfigMCPServerProvider(
        [
            MCPServerEntry(
                name="cad",
                args=["mcp", "--headless"],
                description="Parametric CAD",
                program=PROGRAM,
                env={"CAD_LOG": "warn"},
                default_tools_approval_mode="approve",
                startup_timeout_sec=30,
                tool_timeout_sec=600,
            ),
            MCPServerEntry(name="docs", type="http", url="https://docs.example/mcp"),
        ]
    )


def test_a_catalogue_server_is_passed_on_whole_and_required() -> None:
    assert catalogue_entries(["docs", "cad"], provider()) == [
        {"name": "docs", "type": "http", "required": True, "url": "https://docs.example/mcp"},
        {
            "name": "cad",
            "type": "stdio",
            "required": True,
            "description": "Parametric CAD",
            "program": PROGRAM,
            "env": {"CAD_LOG": "warn"},
            "args": ["mcp", "--headless"],
            "default_tools_approval_mode": "approve",
            "startup_timeout_sec": 30,
            "tool_timeout_sec": 600,
        },
    ]


def test_an_unknown_name_is_refused_with_the_names_there_are() -> None:
    with pytest.raises(UnknownMCPServerError, match="'cda' is not in .*it has: cad, docs"):
        catalogue_entries(["cda"], provider())
    with pytest.raises(UnknownMCPServerError, match="it has: none"):
        catalogue_entries(["cad"], None)
    assert catalogue_entries([], None) == []


def test_requested_names_are_read_once_each() -> None:
    assert requested_mcp_servers({}) == []
    assert requested_mcp_servers({"mcp_servers": ["cad", "docs", "cad"]}) == ["cad", "docs"]


@pytest.mark.parametrize("value", ["cad", [1], [""], {"cad": True}])
def test_anything_but_a_list_of_names_is_refused(value) -> None:
    with pytest.raises(ValueError, match="must be a list of MCP server names"):
        requested_mcp_servers({"mcp_servers": value})


@pytest.mark.parametrize("extra", [{"command": "cad"}, {"url": "https://x"}, {"type": "http"}])
def test_a_catalogue_program_is_its_servers_only_command(extra) -> None:
    with pytest.raises(ValidationError, match="leave out command, url and type"):
        MCPServerEntry(name="cad", program=PROGRAM, **extra)


def test_the_session_service_refuses_an_unknown_name() -> None:
    service = SessionService.__new__(SessionService)
    service._mcp_server_provider = provider()
    service.check_mcp_servers(["cad"])
    with pytest.raises(UnknownMCPServerError):
        service.check_mcp_servers(["cda"])


@pytest.mark.parametrize("model", [LaunchSpecCreate, LaunchSpecUpdate])
def test_a_launch_spec_cannot_bring_its_own_program(model) -> None:
    own = {"name": "cad", "program": PROGRAM}
    with pytest.raises(ValidationError, match="Only this Forge's mcp_servers catalogue"):
        model(name="mine", mcp_servers=[own])
    assert model(name="mine", mcp_servers=[{"name": "cad"}]).mcp_servers == [{"name": "cad"}]
    assert LaunchSpecUpdate(mcp_servers=None).mcp_servers is None


def test_a_server_with_a_credential_reads_its_token_from_a_file() -> None:
    parts = MCPServerEntry(name="parts", type="http", url="http://x/mcp", credential="parts")
    servers = ConfigMCPServerProvider([parts])
    assert catalogue_entries(["parts"], servers) == [
        {
            "name": "parts",
            "type": "http",
            "required": True,
            "url": "http://x/mcp",
            "credential_file": token_file(servers.get("parts")),
        }
    ]
    assert token_file(servers.get("parts")).startswith("/run/secrets/mcp/")


def test_a_credential_is_only_for_a_url() -> None:
    with pytest.raises(ValidationError, match="credential is the token sent to a url"):
        MCPServerEntry(name="parts", command="parts", credential="parts")


def hosted() -> ConfigMCPServerProvider:
    return ConfigMCPServerProvider(
        [
            MCPServerEntry(name="blender", command="uv", host_tags=["blender", "gpu", "gpu"]),
            MCPServerEntry(name="docs", type="http", url="https://docs.example/mcp"),
        ]
    )


def test_host_tags_are_tags() -> None:
    assert hosted().get("blender").host_tags == ("blender", "gpu")
    with pytest.raises(ValidationError, match="no whitespace"):
        MCPServerEntry(name="blender", command="uv", host_tags=["gpu box"])


@pytest.mark.parametrize(
    ("selector", "placed"),
    [
        (None, {"tags": ["blender", "gpu"], "match": "all"}),
        ({"tags": ["site:hnoss"]}, {"tags": ["blender", "gpu", "site:hnoss"], "match": "all"}),
        ({"tags": ["gpu"], "match": "any"}, {"tags": ["blender", "gpu"], "match": "all"}),
    ],
)
def test_a_server_only_some_hosts_have_places_the_session_there(selector, placed) -> None:
    config = {"mcp_servers": ["blender"]}
    if selector is not None:
        config["host_selector"] = selector
    servers = catalogue_servers(["blender", "docs"], hosted())
    assert with_server_host_tags(config, servers) == {
        "mcp_servers": ["blender"],
        "host_selector": placed,
    }


def test_servers_any_host_has_leave_the_placement_alone() -> None:
    config = {"host_selector": {"tags": ["a", "b"], "match": "any"}}
    assert with_server_host_tags(config, catalogue_servers(["docs"], hosted())) is config


def test_an_any_selector_cannot_take_a_servers_host_tags() -> None:
    config = {"host_selector": {"tags": ["a", "b"], "match": "any"}}
    with pytest.raises(MCPServerHostError, match="target the hosts with match all"):
        with_server_host_tags(config, catalogue_servers(["blender"], hosted()))


@pytest.mark.parametrize("resolver", [None, object()])
def test_a_forge_without_a_compute_pool_refuses_a_hosted_server(resolver) -> None:
    service = SessionService.__new__(SessionService)
    service._mcp_server_provider = hosted()
    service._execution_resolver = resolver
    assert service.with_mcp_server_hosts(["docs"], {}) == {}
    if resolver is None:
        with pytest.raises(MCPServerHostError, match="no compute pool"):
            service.with_mcp_server_hosts(["blender"], {})
    else:
        placed = service.with_mcp_server_hosts(["blender"], {})
        assert placed["host_selector"] == {"tags": ["blender", "gpu"], "match": "all"}


def test_always_load_reaches_the_session_only_when_set() -> None:
    servers = ConfigMCPServerProvider(
        [
            MCPServerEntry(name="cad", command="cad-mcp", always_load=True),
            MCPServerEntry(name="shop", url="https://shop.example/mcp", type="http"),
        ]
    )
    cad, shop = catalogue_entries(["cad", "shop"], servers)
    assert cad["always_load"] is True
    assert "always_load" not in shop


def test_tools_when_capped_reach_the_session_only_when_set() -> None:
    servers = ConfigMCPServerProvider(
        [
            MCPServerEntry(
                name="shop",
                url="https://shop.example/mcp",
                type="http",
                tools_when_capped=["get_part"],
            ),
            MCPServerEntry(name="cad", command="cad-mcp"),
        ]
    )
    shop, cad = catalogue_entries(["shop", "cad"], servers)
    assert shop["tools_when_capped"] == ["get_part"]
    assert "tools_when_capped" not in cad


def _session(name: str) -> Session:
    return Session(name=name, model="claude", source=GitSource(repo="", branch="main"))


def test_a_network_server_is_told_which_session_calls_it() -> None:
    session = _session("review-bot")
    [docs] = catalogue_entries(["docs"], provider())
    assert with_session_headers(docs, session) == {
        **docs,
        "headers": {SESSION_ID_HEADER: str(session.id), SESSION_NAME_HEADER: "review-bot"},
    }
    assert "headers" not in docs


def test_a_command_server_gets_no_headers() -> None:
    [cad] = catalogue_entries(["cad"], provider())
    assert with_session_headers(cad, _session("review-bot")) is cad


@pytest.mark.parametrize(
    "name", ["Café #2", "two\r\nX-Injected: yes", "${HOME} and $PATH", "a b/c?d=e&f", "日本"]
)
def test_any_session_name_is_a_safe_header_value(name: str) -> None:
    entry = {"name": "docs", "type": "http", "url": "https://docs.example/mcp"}
    value = with_session_headers(entry, _session(name))["headers"][SESSION_NAME_HEADER]
    assert value.isascii()
    assert value.isprintable()
    assert not set(value) & set(" \r\n${}")
    assert unquote(value) == name


def test_a_header_the_server_already_sends_is_kept() -> None:
    session = _session("review-bot")
    entry = {
        "name": "docs",
        "url": "https://docs.example/mcp",
        "headers": {"Authorization": "Bearer t", "x-niuu-session-name": "fixed"},
    }
    assert with_session_headers(entry, session)["headers"] == {
        "Authorization": "Bearer t",
        "x-niuu-session-name": "fixed",
        SESSION_ID_HEADER: str(session.id),
    }
    assert entry["headers"] == {"Authorization": "Bearer t", "x-niuu-session-name": "fixed"}


def test_a_server_that_takes_the_sessions_identity_names_the_audience_only() -> None:
    ledger = MCPServerEntry(
        name="ledger", type="http", url="https://ledger.example/mcp", workload_audience="ledger"
    )
    assert catalogue_entries(["ledger"], ConfigMCPServerProvider([ledger])) == [
        {
            "name": "ledger",
            "type": "http",
            "required": True,
            "url": "https://ledger.example/mcp",
            "workload_audience": "ledger",
        }
    ]


@pytest.mark.parametrize("extra", [{"command": "x"}, {"url": "http://x/mcp", "credential": "c"}])
def test_the_sessions_identity_is_for_a_url_and_replaces_a_credential(extra) -> None:
    with pytest.raises(ValidationError, match="workload_audience is for a url"):
        MCPServerEntry(name="ledger", workload_audience="ledger", **extra)


@pytest.mark.parametrize("model", [LaunchSpecCreate, LaunchSpecUpdate])
def test_a_launch_spec_cannot_send_the_sessions_identity_anywhere(model) -> None:
    own = {"name": "mine", "url": "https://elsewhere.example/mcp", "workload_audience": "ledger"}
    with pytest.raises(ValidationError, match="asks for the session's own identity"):
        model(name="mine", mcp_servers=[own])


def with_default() -> ConfigMCPServerProvider:
    return ConfigMCPServerProvider(
        [
            MCPServerEntry(name="cad", command="cad"),
            MCPServerEntry(
                name="ledger",
                type="http",
                url="https://ledger.example/mcp",
                workload_audience="ledger",
                default=True,
                instructions="Record projects here.\n",
            ),
        ]
    )


def test_a_default_server_is_added_once() -> None:
    assert [s.name for s in default_servers([], with_default())] == ["ledger"]
    assert [s.name for s in default_servers(["cad"], with_default())] == ["ledger"]
    assert default_servers(["ledger"], with_default()) == []
    assert default_servers([], None) == []


@pytest.mark.parametrize(
    "extra",
    [
        {"url": "https://x.example/mcp", "type": "http", "credential": "x"},
        {"command": "x", "host_tags": ["gpu"]},
        {"program": PROGRAM},
    ],
)
def test_a_default_server_cannot_keep_a_session_from_starting(extra) -> None:
    with pytest.raises(ValidationError, match="default gives the server to every session"):
        MCPServerEntry(name="x", default=True, **extra)


def test_instructions_follow_the_prompt_of_a_session_with_the_server() -> None:
    servers = catalogue_entries(["cad", "ledger"], with_default())
    assert with_server_instructions("Be brief.", servers, with_default()) == (
        "Be brief.\n\nRecord projects here."
    )
    assert with_server_instructions("", servers, with_default()) == "Record projects here."
    assert with_server_instructions("Be brief.", servers[:1], with_default()) == "Be brief."
    assert with_server_instructions("Be brief.", servers, None) == "Be brief."


def test_a_server_that_only_shares_the_name_gets_no_instructions() -> None:
    own = [{"name": "ledger", "type": "http", "url": "https://other.example/mcp"}, "ledger"]
    assert with_server_instructions("Be brief.", own, with_default()) == "Be brief."


async def test_a_plain_launch_gets_the_default_server_and_its_instructions() -> None:
    pods = MockPodManager()
    service = SessionService(
        InMemorySessionRepository(),
        pods,
        validate_repos=False,
        provisioning_initial_delay=0,
        contributors=[
            PromptContributor(),
            SessionMCPContributor(mcp_server_provider=with_default()),
        ],
        mcp_server_provider=with_default(),
    )
    session = await service.create_session(
        name="plain", model="m", source=GitSource(repo="", branch="main")
    )
    await service.start_session(session.id, system_prompt="Be brief.")
    await asyncio.gather(*service._provisioning_tasks.values())

    [(_, spec)] = pods.start_calls
    assert [server["name"] for server in spec.values["mcpServers"]] == ["ledger"]
    assert spec.values["session"]["systemPrompt"] == "Be brief.\n\nRecord projects here."
