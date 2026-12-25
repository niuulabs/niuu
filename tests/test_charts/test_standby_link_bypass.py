"""LEX-3052 r1: Envoy lets the signed StandBy image link through without a JWT.

The phone's notification service fetches it with no credential; the node checks the
link's HMAC. The bypass is an exact GET match on that one path, never a prefix.
"""

from __future__ import annotations

import re
import subprocess

import pytest
import yaml

from tests.test_charts.test_cedar_authz import CHART, envoy_config, render_cedar

JWT = {
    "envoy.enabled": "true",
    "envoy.jwt.enabled": "true",
    "envoy.jwt.issuer": "https://issuer.test",
    "envoy.jwt.audiences[0]": "forge",
    "envoy.jwt.jwksUri": "https://issuer.test/jwks",
    "envoy.jwt.keycloakHost": "issuer.test",
    "envoy.jwt.keycloakTls": "true",
    "envoy.jwt.keycloakPort": "443",
}


def _render(chart_name: str) -> list[dict]:
    if chart_name == "volundr":
        return render_cedar()
    command = ["helm", "template", "test", str(CHART.parent / chart_name)]
    for key, value in JWT.items():
        command.extend(["--set", f"{key}={value}"])
    return [d for d in yaml.safe_load_all(subprocess.check_output(command)) if d]


LINK = "^/api/v1/forge/notifications/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-" + (
    "[0-9a-fA-F]{4}-[0-9a-fA-F]{12}/standby-image$"
)


def _jwt_rules(chart_name: str) -> list[dict]:
    envoy = envoy_config(_render(chart_name))
    filters = envoy["static_resources"]["listeners"][0]["filter_chains"][0]["filters"][0][
        "typed_config"
    ]["http_filters"]
    jwt_authn = next(f for f in filters if f["name"] == "envoy.filters.http.jwt_authn")
    return jwt_authn["typed_config"]["rules"]


@pytest.mark.parametrize("chart_name", ["volundr", "guild"])
def test_only_get_of_the_signed_link_path_skips_the_jwt(chart_name):
    rules = _jwt_rules(chart_name)
    [rule] = [r for r in rules if r["match"].get("safe_regex", {}).get("regex") == LINK]
    assert "requires" not in rule
    assert rule["match"]["headers"] == [{"name": ":method", "exact_match": "GET"}]
    pattern = re.compile(LINK)
    assert pattern.fullmatch(
        "/api/v1/forge/notifications/11111111-1111-4111-8111-111111111111/standby-image"
    )
    assert not pattern.fullmatch("/api/v1/forge/notifications/x/standby-image")
    assert not pattern.fullmatch(
        "/api/v1/forge/notifications/11111111-1111-4111-8111-111111111111/image"
    )


def test_the_same_get_skips_cedar_admission_which_has_no_caller_to_judge():
    listener = envoy_config(_render("volundr"))["static_resources"]["listeners"][0]
    http = listener["filter_chains"][0]["filters"][0]["typed_config"]
    [route] = [
        route
        for route in http["route_config"]["virtual_hosts"][0]["routes"]
        if route["match"].get("safe_regex", {}).get("regex") == LINK
    ]
    assert route["match"]["headers"] == [{"name": ":method", "exact_match": "GET"}]
    assert route["typed_per_filter_config"]["envoy.filters.http.ext_authz"]["disabled"] is True
