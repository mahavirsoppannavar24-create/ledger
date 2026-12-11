from __future__ import annotations

import base64

import pytest

from ledger.config.settings import (
    PlaidSettings,
    QboSettings,
    Secret,
    Settings,
    Unavailable,
)
from ledger.domain import Role
from ledger.errors import ConfigurationError

KEY = base64.b64encode(bytes(range(32))).decode()


def test_empty_environment_starts_with_everything_unavailable() -> None:
    s = Settings.from_env({})
    assert isinstance(s.database, Unavailable)
    assert "LEDGER_DATABASE_URL" in s.database.reason
    caps = {c.name: c for c in s.capabilities()}
    assert not caps["plaid"].available
    assert caps["plaid"].reason is not None
    assert "LEDGER_PLAID_CLIENT_ID" in caps["plaid"].reason
    assert not caps["anthropic_remittance"].available
    assert s.http.port == 18400
    with pytest.raises(ConfigurationError, match="LEDGER_DATABASE_URL"):
        s.require_database()


def test_oidc_without_an_explicit_role_map_is_unavailable() -> None:
    # No implicit identity mapping: an IdP role named "admin" must not become a Ledger role
    # unless the operator mapped it.
    s = Settings.from_env(
        {"LEDGER_OIDC_ISSUER": "https://id.example.com", "LEDGER_OIDC_AUDIENCE": "ledger"}
    )
    assert isinstance(s.oidc, Unavailable)
    assert s.oidc.reason == "not configured: set LEDGER_OIDC_ROLE_MAP"
    with pytest.raises(ConfigurationError, match="LEDGER_OIDC_ROLE_MAP"):
        s.require_oidc()


def test_malformed_values_fail_fast() -> None:
    with pytest.raises(ConfigurationError, match="LEDGER_HTTP_PORT"):
        Settings.from_env({"LEDGER_HTTP_PORT": "eighty"})
    with pytest.raises(ConfigurationError, match="LEDGER_PLAID_ENVIRONMENT"):
        Settings.from_env(
            {
                "LEDGER_PLAID_CLIENT_ID": "c",
                "LEDGER_PLAID_SECRET": "s",
                "LEDGER_PLAID_ENVIRONMENT": "prod",
            }
        )
    for days in ("0", "731", "ninety"):
        with pytest.raises(ConfigurationError, match="LEDGER_PLAID_DAYS_REQUESTED"):
            Settings.from_env(
                {
                    "LEDGER_PLAID_CLIENT_ID": "c",
                    "LEDGER_PLAID_SECRET": "s",
                    "LEDGER_PLAID_DAYS_REQUESTED": days,
                }
            )
    with pytest.raises(ConfigurationError, match="LEDGER_TOKEN_KEYS"):
        Settings.from_env({"LEDGER_TOKEN_KEYS": "k1:" + base64.b64encode(b"short").decode()})
    with pytest.raises(ConfigurationError, match="LEDGER_OIDC_ALGORITHMS"):
        Settings.from_env(
            {
                "LEDGER_OIDC_ISSUER": "https://id.example.com",
                "LEDGER_OIDC_AUDIENCE": "ledger",
                "LEDGER_OIDC_ROLE_MAP": "ledger-admin=admin",
                "LEDGER_OIDC_ALGORITHMS": "HS256",
            }
        )


def test_configured_integrations() -> None:
    s = Settings.from_env(
        {
            "LEDGER_DATABASE_URL": "postgresql://ledger@db/ledger",
            "LEDGER_TOKEN_KEYS": f"k1:{KEY}",
            "LEDGER_PLAID_CLIENT_ID": "cid",
            "LEDGER_PLAID_SECRET": "psecret",
            "LEDGER_QBO_CLIENT_ID": "qid",
            "LEDGER_QBO_CLIENT_SECRET": "qsecret",
            "LEDGER_QBO_REDIRECT_URI": "https://ledger.example.com/connections/qbo/callback",
            "LEDGER_OIDC_ISSUER": "https://id.example.com/",
            "LEDGER_OIDC_AUDIENCE": "ledger",
            "LEDGER_OIDC_ROLE_MAP": "ar-clerk=preparer,controller=approver",
        }
    )
    assert isinstance(s.plaid, PlaidSettings)
    assert s.plaid.base_url == "https://sandbox.plaid.com"
    assert s.plaid.days_requested == 90
    assert isinstance(s.qbo, QboSettings)
    assert not s.qbo.writeback_enabled
    caps = {c.name: c for c in s.capabilities()}
    assert caps["qbo"].available
    assert not caps["qbo_writeback"].available
    assert caps["credential_storage"].available
    oidc = s.require_oidc()
    assert oidc.issuer == "https://id.example.com"
    assert oidc.role_map == {"ar-clerk": Role.PREPARER, "controller": Role.APPROVER}
    assert s.require_token_keys()[0].material() == bytes(range(32))


def test_secrets_never_render() -> None:
    secret = Secret("hunter2")
    assert "hunter2" not in repr(secret)
    assert "hunter2" not in str(secret)
    s = Settings.from_env({"LEDGER_PLAID_CLIENT_ID": "c", "LEDGER_PLAID_SECRET": "hunter2"})
    assert "hunter2" not in repr(s)
