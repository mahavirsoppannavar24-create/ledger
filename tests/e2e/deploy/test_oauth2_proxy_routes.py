"""The shipped oauth2-proxy example against the service's routes.

The proxy is the only public entry point of the Compose deployment, so its ``skip_auth_routes``
decide which routes are reachable without a signed-in user. Provider webhooks must be (Plaid and
Intuit cannot hold a session; the service verifies their signatures), and nothing else that
carries data may be. The rules are evaluated the way oauth2-proxy evaluates them: ``METHOD=regex``
with an unanchored regex search over the request path, so a rule that is not anchored at both ends
would exempt more than it names.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from urllib.parse import urlsplit

import pytest

from ledger.service.api import API_PREFIX
from ledger.service.app import openapi_schema
from testkit.builders import REPO_ROOT

PROXY_CONFIG = REPO_ROOT / "deploy" / "oauth2-proxy" / "oauth2-proxy.cfg.example"
ENV_EXAMPLE = REPO_ROOT / ".env.example"

# Exemptions that are intended. Anything else the rules let through is a finding.
_PUBLIC = {
    ("GET", f"{API_PREFIX}/healthz"),
    ("POST", f"{API_PREFIX}/webhooks/plaid"),
    ("POST", f"{API_PREFIX}/webhooks/qbo"),
}

_HTTP_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")


@dataclass(frozen=True)
class SkipRule:
    method: str
    pattern: re.Pattern[str]

    def exempts(self, method: str, path: str) -> bool:
        return method == self.method and self.pattern.search(path) is not None


def _rules() -> list[SkipRule]:
    config = tomllib.loads(PROXY_CONFIG.read_text(encoding="utf-8"))
    rules: list[SkipRule] = []
    for entry in config["skip_auth_routes"]:
        method, sep, regex = entry.partition("=")
        # A bare regex (no method) or a negated rule ("METHOD!=regex") exempts every method or
        # every other path; neither belongs in this deployment.
        assert sep and method in _HTTP_METHODS, f"{entry!r}: restrict the rule to one method"
        assert regex.startswith("^") and regex.endswith("$"), f"{entry!r}: anchor both ends"
        rules.append(SkipRule(method, re.compile(regex)))
    return rules


def _exempt(method: str, path: str) -> bool:
    return any(rule.exempts(method, path) for rule in _rules())


def _concrete(path_template: str) -> str:
    return re.sub(r"\{[^}]+\}", "00000000-0000-0000-0000-000000000001", path_template)


def test_every_rule_is_method_restricted_and_anchored() -> None:
    assert {rule.method for rule in _rules()} == {"GET", "POST"}


def test_every_provider_webhook_route_passes_the_proxy() -> None:
    paths = openapi_schema()["paths"]
    webhooks = {
        (method.upper(), path)
        for path, operations in paths.items()
        for method, operation in operations.items()
        if "webhooks" in operation.get("tags", ())
    }
    assert webhooks == {(m, p) for m, p in _PUBLIC if "/webhooks/" in p}
    for method, path in webhooks:
        assert _exempt(method, path), f"{method} {path} would be answered by the proxy"


def test_the_configured_plaid_webhook_url_passes_the_proxy() -> None:
    values = dict(
        line.split("=", 1)
        for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    )
    path = urlsplit(values["LEDGER_PLAID_WEBHOOK_URL"]).path
    assert _exempt("POST", path)


def test_no_other_api_operation_is_exempt() -> None:
    for path, operations in openapi_schema()["paths"].items():
        concrete = _concrete(path)
        for method in operations:
            pair = (method.upper(), path)
            assert _exempt(*pair) == (pair in _PUBLIC), pair
            assert _exempt(method.upper(), concrete) == (pair in _PUBLIC), (method, concrete)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/webhooks/plaid"),
        ("PUT", "/api/v1/webhooks/qbo"),
        ("POST", "/api/v1/webhooks/plaid/extra"),
        ("POST", "/api/v1/webhooks/plaidx"),
        ("POST", "/api/v1/webhooks/"),
        ("POST", "/api/v1/webhooks/stripe"),
        ("POST", "/prefix/api/v1/webhooks/qbo"),
        ("POST", "/api/v1/healthz"),
        ("GET", "/api/v1/healthz/extra"),
        ("GET", "/api/v1/readyz"),
        ("GET", "/ui/"),
        ("POST", "/ui/w/x/proposals/y/approve"),
    ],
)
def test_near_misses_need_a_session(method: str, path: str) -> None:
    assert not _exempt(method, path)
