"""Plaid gateway: Link, token exchange, /transactions/sync drains and mapping, error handling."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from integrations.fakes import (
    PLAID_SECRET,
    FakePlaidApi,
    RecordingSleep,
    json_response,
    no_sleep,
    plaid_error,
    plaid_error_response,
    plaid_settings,
    plaid_transaction,
    raw_response,
    read_testdata_bytes,
    sync_page,
)
from ledger.canonical import content_id
from ledger.domain import SourceSystem, TxnStatus
from ledger.errors import ConfigurationError, ProviderError, ReauthorizationRequired
from ledger.integrations.http import RetryPolicy
from ledger.integrations.plaid import PlaidHttpGateway, build_plaid_gateway
from ledger.integrations.plaid.mapping import map_transaction
from testkit.clock import FixedClock

ACCOUNT = "BxBXxLj1m4HMXBm9WZZmCWVbPjX16EHwv99vp"
LEDGER_ACCOUNT = "acct_operating"
ITEM = "M5eVJqLnv3tbzdngLDp9FL5OlDNxlNhlE55op"
MAPPING = {ACCOUNT: LEDGER_ACCOUNT}


def ledger_id(plaid_id: str) -> str:
    return content_id("txn", "plaid", LEDGER_ACCOUNT, plaid_id)


def gateway(api: FakePlaidApi, *, sleep: Any = no_sleep, **kwargs: Any) -> PlaidHttpGateway:
    return PlaidHttpGateway(
        plaid_settings(),
        clock=FixedClock(),
        transport=api.transport(),
        sleep=sleep,
        jitter=lambda: 1.0,
        **kwargs,
    )


def with_item(api: FakePlaidApi) -> FakePlaidApi:
    return api.on("/item/get", raw_response(200, read_testdata_bytes("plaid/item_get.json")))


# -- Link and token exchange -------------------------------------------------------------------


def test_link_token_request_shape_and_response() -> None:
    api = FakePlaidApi().on(
        "/link/token/create", raw_response(200, read_testdata_bytes("plaid/link_token_create.json"))
    )
    token = gateway(api).create_link_token(client_user_id="user-7f3a")

    (body,) = api.bodies("/link/token/create")
    assert body == {
        "client_name": "Ledger Test",
        "language": "en",
        "country_codes": ["US", "CA"],
        "user": {"client_user_id": "user-7f3a"},
        "products": ["transactions"],
        "transactions": {"days_requested": 90},
        "webhook": "https://ledger.example.com/webhooks/plaid",
    }
    assert token.expiration == datetime(2026, 3, 2, 16, 0, tzinfo=UTC)
    assert token.request_id == "XQVgFigpGHXkb0b"
    assert "link-sandbox" not in repr(token)


def test_update_mode_link_token_names_the_item_and_requests_no_products() -> None:
    # Plaid Link update mode: /link/token/create with the Item's access_token and without
    # products, so the existing Item is re-authenticated instead of a new one being created.
    api = FakePlaidApi().on(
        "/link/token/create", raw_response(200, read_testdata_bytes("plaid/link_token_create.json"))
    )
    gateway(api).create_link_token(client_user_id="user-7f3a", access_token="access-sandbox-x")
    (body,) = api.bodies("/link/token/create")
    assert body["access_token"] == "access-sandbox-x"
    assert "products" not in body
    assert "transactions" not in body  # history depth is fixed when the Item was created
    assert body["user"] == {"client_user_id": "user-7f3a"}
    assert body["webhook"] == "https://ledger.example.com/webhooks/plaid"


def test_item_status_reports_item_errors_and_consent_expiry() -> None:
    healthy = with_item(FakePlaidApi())
    status = gateway(healthy).item_status(access_token="a")
    assert status.item_id == "M5eVJqLnv3tbzdngLDp9FL5OlDNxlNhlE55op"
    assert status.error_code is None and status.consent_expiration_time is None

    broken = json.loads(read_testdata_bytes("plaid/item_get.json"))
    broken["item"]["error"] = json.loads(
        read_testdata_bytes("plaid/error_item_login_required.json")
    )
    broken["item"]["consent_expiration_time"] = "2026-04-01T00:00:00Z"
    api = FakePlaidApi().on("/item/get", raw_response(200, json.dumps(broken).encode()))
    status = gateway(api).item_status(access_token="a")
    assert status.error_code == "ITEM_LOGIN_REQUIRED"
    assert status.consent_expiration_time == datetime(2026, 4, 1, tzinfo=UTC)


def test_link_token_requests_the_configured_history_depth() -> None:
    api = FakePlaidApi().on(
        "/link/token/create", raw_response(200, read_testdata_bytes("plaid/link_token_create.json"))
    )
    PlaidHttpGateway(
        plaid_settings(days_requested=730), clock=FixedClock(), transport=api.transport()
    ).create_link_token(client_user_id="u1")
    assert api.bodies("/link/token/create")[0]["transactions"] == {"days_requested": 730}


def test_link_token_omits_webhook_when_not_configured() -> None:
    api = FakePlaidApi().on(
        "/link/token/create", raw_response(200, read_testdata_bytes("plaid/link_token_create.json"))
    )
    PlaidHttpGateway(
        plaid_settings(webhook_url=None), clock=FixedClock(), transport=api.transport()
    ).create_link_token(client_user_id="u1")
    assert "webhook" not in api.bodies("/link/token/create")[0]


def test_client_name_longer_than_plaid_allows_is_a_configuration_error() -> None:
    with pytest.raises(ConfigurationError, match="LEDGER_PLAID_CLIENT_NAME"):
        build_plaid_gateway(plaid_settings(client_name="x" * 31), clock=FixedClock())


def test_exchange_public_token() -> None:
    api = FakePlaidApi().on(
        "/item/public_token/exchange",
        raw_response(200, read_testdata_bytes("plaid/item_public_token_exchange.json")),
    )
    creds = gateway(api).exchange_public_token("public-sandbox-123")
    assert api.bodies("/item/public_token/exchange") == [{"public_token": "public-sandbox-123"}]
    assert creds.item_id == ITEM
    assert creds.access_token.startswith("access-sandbox-")
    assert "access-sandbox" not in repr(creds)


def test_exchange_is_not_repeated_when_the_outcome_is_unknown() -> None:
    api = FakePlaidApi().on(
        "/item/public_token/exchange",
        httpx.ReadTimeout("timed out"),
        raw_response(200, read_testdata_bytes("plaid/item_public_token_exchange.json")),
    )
    with pytest.raises(ProviderError, match="outcome unknown") as info:
        gateway(api).exchange_public_token("public-sandbox-123")
    assert not info.value.retryable
    assert len(api.bodies("/item/public_token/exchange")) == 1


def test_exchange_is_repeated_when_the_request_never_left() -> None:
    api = FakePlaidApi().on(
        "/item/public_token/exchange",
        httpx.ConnectError("refused"),
        raw_response(200, read_testdata_bytes("plaid/item_public_token_exchange.json")),
    )
    assert gateway(api).exchange_public_token("public-sandbox-123").item_id == ITEM
    assert len(api.bodies("/item/public_token/exchange")) == 2


def test_remove_item() -> None:
    api = FakePlaidApi().on("/item/remove", json_response(200, {"request_id": "r"}))
    gateway(api).remove_item(access_token="access-sandbox-x")
    assert api.bodies("/item/remove") == [{"access_token": "access-sandbox-x"}]


# -- /transactions/sync -------------------------------------------------------------------------


def test_known_item_id_skips_item_get() -> None:
    # The caller knows the item id from the token exchange; no /item/get request is made and
    # the given id scopes every SourceRef.
    api = FakePlaidApi().on(
        "/transactions/sync",
        raw_response(200, read_testdata_bytes("plaid/transactions_sync_page1.json")),
        raw_response(200, read_testdata_bytes("plaid/transactions_sync_page2.json")),
    )
    result = gateway(api).sync_transactions(
        access_token="access-sandbox-x",
        cursor="cursor-0",
        ledger_account_ids=MAPPING,
        item_id="item-known-1",
    )
    assert api.bodies("/item/get") == []
    assert result.added
    assert {t.source.scope for t in (*result.added, *result.modified)} == {"item-known-1"}


def test_drains_all_pages_and_maps_documented_fields() -> None:
    api = with_item(FakePlaidApi()).on(
        "/transactions/sync",
        raw_response(200, read_testdata_bytes("plaid/transactions_sync_page1.json")),
        raw_response(200, read_testdata_bytes("plaid/transactions_sync_page2.json")),
    )
    result = gateway(api).sync_transactions(
        access_token="access-sandbox-x", cursor="cursor-0", ledger_account_ids=MAPPING
    )

    bodies = api.bodies("/transactions/sync")
    assert [b.get("cursor") for b in bodies] == ["cursor-0", bodies[1]["cursor"]]
    assert bodies[1]["cursor"].endswith("CDkkV")
    for body in bodies:
        assert body["count"] == 500
        assert body["options"] == {"include_original_description": True}
        assert body["access_token"] == "access-sandbox-x"
    assert result.pages == 2 and result.restarts == 0
    assert result.next_cursor.endswith("CDkkW")
    assert result.update_status == "HISTORICAL_UPDATE_COMPLETE"
    assert [a.account_id for a in result.accounts] == [ACCOUNT]
    assert result.accounts[0].currency == "USD" and result.accounts[0].mask == "0000"

    by_source = {t.source.external_id: t for t in result.added}
    # The pending hardware purchase was added and removed within this drain: never reported.
    assert set(by_source) == {
        "lPNjeW1nR6CDn5okmGQ6hEpMo4lLNoSrzqDje",
        "posted-hw-0042",
        "check-1187",
    }
    assert result.modified == ()
    assert result.removed == ()
    assert result.skipped == ()

    deposit = by_source["lPNjeW1nR6CDn5okmGQ6hEpMo4lLNoSrzqDje"]
    assert deposit.txn_id == ledger_id("lPNjeW1nR6CDn5okmGQ6hEpMo4lLNoSrzqDje")
    assert deposit.account_id == LEDGER_ACCOUNT
    assert deposit.source.system is SourceSystem.PLAID
    assert deposit.source.scope == ITEM
    assert deposit.source.external_type == "transaction"
    assert deposit.amount.minor == 125010 and deposit.amount.currency == "USD"  # inflow
    assert deposit.status is TxnStatus.POSTED
    assert deposit.booked_date == date(2026, 2, 27)
    assert deposit.value_date == date(2026, 2, 26)
    assert deposit.description.startswith("ORIG CO NAME:ACME")  # original_description wins
    assert deposit.counterparty_name == "Acme Property Holdings"  # payer for an inflow
    assert deposit.reference == "INV-1042"
    assert len(deposit.version) == 64

    check = by_source["check-1187"]
    assert check.amount.minor == -240000  # outflow
    assert check.counterparty_name == "Fabrikam Roofing"  # payee for an outflow, never the payer
    assert check.check_number == "1187"
    assert check.description == "CHECK 1187"  # no original_description -> name
    assert check.value_date is None


def test_pending_to_posted_across_drains_links_and_removes() -> None:
    """The pending transaction was stored by an earlier sync; this drain posts it."""
    pending = "pending-hw-0042"
    api = with_item(FakePlaidApi()).on(
        "/transactions/sync",
        sync_page(
            added=[
                plaid_transaction(
                    "posted-hw-0042",
                    Decimal("91.15"),
                    pending_transaction_id=pending,
                    merchant_name="City Hardware",
                )
            ],
            removed=[{"account_id": ACCOUNT, "transaction_id": pending}],
            next_cursor="c2",
            has_more=False,
        ),
    )
    result = gateway(api).sync_transactions(
        access_token="a", cursor="c1", ledger_account_ids=MAPPING
    )
    (posted,) = result.added
    assert result.removed == (ledger_id(pending),)
    assert posted.pending_link == ledger_id(pending)
    assert posted.status is TxnStatus.POSTED
    assert posted.amount.minor == -9115  # amounts may differ from the pending authorisation
    assert posted.counterparty_name == "City Hardware"


def test_mutation_during_pagination_restarts_from_the_drain_start_cursor() -> None:
    page1 = sync_page(
        added=[plaid_transaction("t1", Decimal("1.00"))], next_cursor="c1", has_more=True
    )
    api = with_item(FakePlaidApi()).on(
        "/transactions/sync",
        page1,
        plaid_error_response("error_mutation_during_pagination"),
        page1,
        sync_page(
            added=[plaid_transaction("t2", Decimal("2.00"))], next_cursor="c2", has_more=False
        ),
    )
    result = gateway(api).sync_transactions(
        access_token="a", cursor="c0", ledger_account_ids=MAPPING
    )
    assert [b.get("cursor") for b in api.bodies("/transactions/sync")] == ["c0", "c1", "c0", "c1"]
    assert result.restarts == 1
    assert result.next_cursor == "c2"
    # Page 1 of the abandoned attempt is not double counted.
    assert sorted(t.source.external_id for t in result.added) == ["t1", "t2"]


def test_mutation_restart_from_an_initial_sync_omits_the_cursor() -> None:
    api = with_item(FakePlaidApi()).on(
        "/transactions/sync",
        sync_page(next_cursor="c1", has_more=True),
        plaid_error_response("error_mutation_during_pagination"),
        sync_page(next_cursor="c1", has_more=True),
        sync_page(next_cursor="c2", has_more=False),
    )
    gateway(api).sync_transactions(access_token="a", cursor=None, ledger_account_ids=MAPPING)
    assert ["cursor" in b for b in api.bodies("/transactions/sync")] == [False, True, False, True]


def test_gives_up_after_three_restarts_with_a_retryable_error() -> None:
    api = with_item(FakePlaidApi()).on(
        "/transactions/sync",
        *[
            r
            for _ in range(4)
            for r in (
                sync_page(next_cursor="c1", has_more=True),
                plaid_error_response("error_mutation_during_pagination"),
            )
        ],
    )
    with pytest.raises(ProviderError) as info:
        gateway(api).sync_transactions(access_token="a", cursor="c0", ledger_account_ids=MAPPING)
    assert info.value.retryable
    assert info.value.provider_code == "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"
    assert len(api.bodies("/transactions/sync")) == 8


def test_not_ready_returns_nothing_and_keeps_the_cursor() -> None:
    api = with_item(FakePlaidApi()).on(
        "/transactions/sync",
        raw_response(200, read_testdata_bytes("plaid/transactions_sync_not_ready.json")),
    )
    result = gateway(api).sync_transactions(
        access_token="a", cursor="c-old", ledger_account_ids=MAPPING
    )
    assert result.next_cursor == "c-old"
    assert result.update_status == "NOT_READY"
    assert (result.added, result.modified, result.removed) == ((), (), ())

    api2 = with_item(FakePlaidApi()).on(
        "/transactions/sync",
        raw_response(200, read_testdata_bytes("plaid/transactions_sync_not_ready.json")),
    )
    first = gateway(api2).sync_transactions(
        access_token="a", cursor=None, ledger_account_ids=MAPPING
    )
    assert first.next_cursor == ""


def test_coalesces_changes_within_one_drain() -> None:
    api = with_item(FakePlaidApi()).on(
        "/transactions/sync",
        sync_page(
            added=[
                plaid_transaction("new", Decimal("5.00")),
                plaid_transaction("gone", Decimal("6.00")),
            ],
            modified=[plaid_transaction("old", Decimal("7.00"))],
            next_cursor="c1",
            has_more=True,
        ),
        sync_page(
            modified=[
                plaid_transaction("new", Decimal("5.50")),
                plaid_transaction("old", Decimal("7.25")),
            ],
            removed=[{"account_id": ACCOUNT, "transaction_id": "gone"}],
            next_cursor="c2",
            has_more=True,
        ),
        sync_page(
            removed=[{"account_id": ACCOUNT, "transaction_id": "old"}],
            next_cursor="c3",
            has_more=False,
        ),
    )
    result = gateway(api).sync_transactions(
        access_token="a", cursor="c0", ledger_account_ids=MAPPING
    )
    assert [(t.source.external_id, t.amount.minor) for t in result.added] == [("new", -550)]
    assert result.modified == ()
    assert result.removed == (ledger_id("old"),)


def test_unmapped_accounts_and_unusable_currencies_are_reported_not_dropped() -> None:
    other = "unmapped-account"
    api = with_item(FakePlaidApi()).on(
        "/transactions/sync",
        sync_page(
            added=[
                plaid_transaction("ok", Decimal("10.00")),
                plaid_transaction("elsewhere", Decimal("1.00"), account_id=other),
                plaid_transaction(
                    "btc",
                    Decimal("0.00012"),
                    iso_currency_code=None,
                    unofficial_currency_code="XBT",
                ),
                plaid_transaction("xyz", Decimal("1.00"), iso_currency_code="XYZ"),
                plaid_transaction("float-artifact", Decimal("0.30000000000000004")),
            ],
            removed=[{"account_id": other, "transaction_id": "elsewhere-removed"}],
            next_cursor="c1",
            has_more=False,
        ),
    )
    result = gateway(api).sync_transactions(
        access_token="a", cursor="c0", ledger_account_ids=MAPPING
    )
    assert [t.source.external_id for t in result.added] == ["ok"]
    assert {s.plaid_transaction_id: s.reason for s in result.skipped} == {
        "elsewhere": "account_not_mapped",
        "btc": "unofficial_currency:XBT",
        "xyz": "unsupported_currency:XYZ",
        "float-artifact": "amount_precision:USD",
        "elsewhere-removed": "account_not_mapped",
    }
    # Enough to act on each reject without the raw payload.
    by_id = {s.plaid_transaction_id: s for s in result.skipped}
    btc = by_id["btc"]
    assert (btc.amount_text, btc.currency_code, btc.date) == ("0.00012", "XBT", "2026-02-27")
    assert btc.description == "TEST btc" and btc.plaid_account_id == ACCOUNT
    assert by_id["float-artifact"].amount_text == "0.30000000000000004"
    removal = by_id["elsewhere-removed"]
    assert removal.plaid_account_id == other and removal.amount_text is None


def test_decimal_amounts_are_exact_and_negated() -> None:
    # Raw JSON with the classic binary-float trap: 0.1 + 0.2 must be exactly 0.3.
    body = (
        b'{"accounts":[],"added":['
        b'{"transaction_id":"a","account_id":"' + ACCOUNT.encode() + b'","amount":0.1,'
        b'"iso_currency_code":"USD","date":"2026-02-01","name":"A","pending":false},'
        b'{"transaction_id":"b","account_id":"' + ACCOUNT.encode() + b'","amount":0.2,'
        b'"iso_currency_code":"USD","date":"2026-02-01","name":"B","pending":false},'
        b'{"transaction_id":"c","account_id":"' + ACCOUNT.encode() + b'","amount":-1500,'
        b'"iso_currency_code":"JPY","date":"2026-02-01","name":"C","pending":true},'
        b'{"transaction_id":"d","account_id":"' + ACCOUNT.encode() + b'","amount":-12.345,'
        b'"iso_currency_code":"KWD","date":"2026-02-01","name":"D","pending":false}'
        b'],"modified":[],"removed":[],"next_cursor":"c1","has_more":false,'
        b'"transactions_update_status":"HISTORICAL_UPDATE_COMPLETE","request_id":"r"}'
    )
    api = with_item(FakePlaidApi()).on("/transactions/sync", raw_response(200, body))
    result = gateway(api).sync_transactions(
        access_token="a", cursor="c0", ledger_account_ids=MAPPING
    )
    amounts = {t.source.external_id: t.amount for t in result.added}
    assert amounts["a"].minor + amounts["b"].minor == -30
    assert (amounts["c"].minor, amounts["c"].currency) == (1500, "JPY")
    assert (amounts["d"].minor, amounts["d"].currency) == (12345, "KWD")
    assert next(t for t in result.added if t.source.external_id == "c").status is TxnStatus.PENDING


@given(
    st.decimals(
        min_value=Decimal("-1000000"), max_value=Decimal("1000000"), places=2, allow_nan=False
    )
)
def test_mapping_negates_every_two_place_amount_exactly(amount: Decimal) -> None:
    txn = map_transaction(
        plaid_transaction("p", amount), item_id=ITEM, ledger_account_id=LEDGER_ACCOUNT
    )
    assert txn.amount.minor == int(-amount * 100)


def test_version_tracks_used_fields_only() -> None:
    base = plaid_transaction("v", Decimal("10.00"), merchant_name="Shop")
    v1 = map_transaction(base, item_id=ITEM, ledger_account_id=LEDGER_ACCOUNT).version
    cosmetic = {**base, "logo_url": "https://example.com/logo.png", "category": ["Shops"]}
    assert map_transaction(cosmetic, item_id=ITEM, ledger_account_id=LEDGER_ACCOUNT).version == v1
    changed = {**base, "amount": Decimal("10.01")}
    assert map_transaction(changed, item_id=ITEM, ledger_account_id=LEDGER_ACCOUNT).version != v1


def test_counterparty_fallbacks_skip_intermediaries() -> None:
    raw = plaid_transaction(
        "cp",
        Decimal("-40.00"),
        counterparties=[
            {"name": "Venmo", "type": "payment_app"},
            {"name": "Jordan Lee", "type": "merchant"},
        ],
        merchant_name="Venmo",
    )
    txn = map_transaction(raw, item_id=ITEM, ledger_account_id=LEDGER_ACCOUNT)
    assert txn.counterparty_name == "Jordan Lee"


# -- errors ---------------------------------------------------------------------------------------


def test_item_login_required_maps_to_reauthorization() -> None:
    api = with_item(FakePlaidApi()).on(
        "/transactions/sync", plaid_error_response("error_item_login_required")
    )
    with pytest.raises(ReauthorizationRequired) as info:
        gateway(api).sync_transactions(access_token="a", cursor="c0", ledger_account_ids=MAPPING)
    assert info.value.provider_code == "ITEM_LOGIN_REQUIRED"
    assert info.value.request_id == "HNTDNrA8F1shFEW"
    assert not info.value.retryable
    assert PLAID_SECRET not in str(info.value)


def test_rate_limit_is_retried_with_backoff() -> None:
    sleep = RecordingSleep()
    api = with_item(FakePlaidApi()).on(
        "/transactions/sync",
        plaid_error("TRANSACTIONS_SYNC_LIMIT", "RATE_LIMIT_EXCEEDED", status=429),
        sync_page(next_cursor="c1", has_more=False),
    )
    result = gateway(api, sleep=sleep).sync_transactions(
        access_token="a", cursor="c0", ledger_account_ids=MAPPING
    )
    assert result.next_cursor == "c1"
    assert sleep.calls == [1.0]


def test_persistent_internal_error_keeps_plaid_code_and_is_retryable() -> None:
    api = with_item(FakePlaidApi()).on(
        "/transactions/sync", plaid_error("INTERNAL_SERVER_ERROR", "API_ERROR", status=500)
    )
    with pytest.raises(ProviderError) as info:
        gateway(api, retry_policy=RetryPolicy(max_attempts=3)).sync_transactions(
            access_token="a", cursor="c0", ledger_account_ids=MAPPING
        )
    assert info.value.retryable
    assert info.value.provider_code == "INTERNAL_SERVER_ERROR"
    assert len(api.bodies("/transactions/sync")) == 3


def test_invalid_request_is_not_retried() -> None:
    api = with_item(FakePlaidApi()).on(
        "/transactions/sync", plaid_error("INVALID_FIELD", "INVALID_REQUEST")
    )
    with pytest.raises(ProviderError) as info:
        gateway(api).sync_transactions(access_token="a", cursor="c0", ledger_account_ids=MAPPING)
    assert not info.value.retryable
    assert len(api.bodies("/transactions/sync")) == 1


def test_has_more_with_unchanged_cursor_is_rejected() -> None:
    api = with_item(FakePlaidApi()).on(
        "/transactions/sync",
        sync_page(next_cursor="c1", has_more=True),
        sync_page(next_cursor="c1", has_more=True),
    )
    with pytest.raises(ProviderError, match="unchanged cursor"):
        gateway(api).sync_transactions(access_token="a", cursor="c0", ledger_account_ids=MAPPING)
