"""QuickBooks Online snapshots: paged queries, CDC, mapping, throttling and error mapping."""

from __future__ import annotations

import copy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest

from integrations.fakes import (
    REALM,
    FakeQboApi,
    QueryTable,
    RecordingSleep,
    json_response,
    qbo_settings,
    query_response,
    raw_response,
    read_testdata,
    read_testdata_bytes,
)
from ledger.canonical import content_id
from ledger.contracts.providers import QboEntity
from ledger.domain import Direction, ItemKind, PaymentTerms, SourceSystem
from ledger.errors import ProviderError
from ledger.integrations.http import RetryPolicy
from ledger.integrations.qbo import QboHttpGateway
from testkit.clock import FixedClock

TOKEN = "AT-test"


def gateway(api: FakeQboApi, *, clock: FixedClock | None = None, **kwargs: Any) -> QboHttpGateway:
    return QboHttpGateway(
        qbo_settings(),
        clock=clock or FixedClock(),
        transport=api.transport(),
        sleep=kwargs.pop("sleep", lambda _: None),
        jitter=lambda: 1.0,
        monotonic=lambda: 0.0,
        **kwargs,
    )


def company(api: FakeQboApi) -> FakeQboApi:
    return api.on(
        "GET", "query:Preferences", raw_response(200, read_testdata_bytes("qbo/preferences.json"))
    ).on("GET", "query:Term", raw_response(200, read_testdata_bytes("qbo/terms.json")))


def item_id(entity: str, eid: str) -> str:
    return content_id("item", "qbo", REALM, entity, eid)


def cp_id(entity: str, eid: str) -> str:
    return content_id("cp", "qbo", REALM, entity, eid)


def invoice(eid: str, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = copy.deepcopy(read_testdata("qbo/invoice.json"))
    row["Id"] = eid
    row.update(overrides)
    return row


def full_fetch_api(invoices: list[list[dict[str, Any]]]) -> FakeQboApi:
    api = company(FakeQboApi())
    api.on("GET", "query:Invoice", *[query_response("Invoice", page) for page in invoices])
    api.on("GET", "query:Bill", query_response("Bill", [read_testdata("qbo/bill.json")]))
    api.on(
        "GET", "query:Customer", query_response("Customer", [read_testdata("qbo/customer.json")])
    )
    api.on("GET", "query:Vendor", query_response("Vendor", [read_testdata("qbo/vendor.json")]))
    api.on(
        "GET", "query:Account", query_response("Account", [read_testdata("qbo/account_bank.json")])
    )
    return api


def test_every_data_request_carries_minorversion_accept_and_bearer() -> None:
    api = full_fetch_api([[invoice("130")]])
    gateway(api).fetch_full(realm_id=REALM, access_token=TOKEN)
    assert api.requests
    for request in api.api_requests():
        assert request.url.host == "sandbox-quickbooks.api.intuit.com"
        assert request.url.params["minorversion"] == "75"
        assert request.headers["accept"] == "application/json"
        assert request.headers["authorization"] == f"Bearer {TOKEN}"


def full_fetch_table(table: QueryTable) -> FakeQboApi:
    api = full_fetch_api([])
    api.routes.pop(("GET", "query:Invoice"))
    return api.on("GET", "query:Invoice", table)


def test_full_fetch_pages_open_items_and_maps_them() -> None:
    rows = [invoice(str(1000 + i), DocNumber=f"INV-{i}") for i in range(1000)] + [invoice("130")]
    api = full_fetch_table(QueryTable("Invoice", rows))
    snapshot = gateway(api).fetch_full(realm_id=REALM, access_token=TOKEN)

    statements = [r.url.params["query"] for r in api.matching("GET", "query:Invoice")]
    # Pages overlap by 50 rows so that rows moving between page reads cannot be skipped.
    assert statements == [
        "SELECT * FROM Invoice WHERE Balance > '0' ORDERBY Id STARTPOSITION 1 MAXRESULTS 1000",
        "SELECT * FROM Invoice WHERE Balance > '0' ORDERBY Id STARTPOSITION 951 MAXRESULTS 1000",
    ]
    assert [r.url.params["query"] for r in api.matching("GET", "query:Account")] == [
        "SELECT * FROM Account WHERE AccountType = 'Bank' ORDERBY Id STARTPOSITION 1 "
        "MAXRESULTS 1000"
    ]
    assert "ORDERBY" not in api.matching("GET", "query:Preferences")[0].url.params["query"]
    assert "Active IN (true, false)" in api.matching("GET", "query:Customer")[0].url.params["query"]

    assert len(snapshot.items) == 1002  # 1001 invoices + 1 bill
    items = {i.item_id: i for i in snapshot.items}
    inv = items[item_id("Invoice", "130")]
    assert inv.kind is ItemKind.INVOICE and inv.direction is Direction.RECEIVABLE
    assert inv.source.system is SourceSystem.QBO and inv.source.scope == REALM
    assert (inv.source.external_type, inv.source.external_id) == ("Invoice", "130")
    assert inv.version == "st3"
    assert inv.doc_number == "INV-1042"
    assert inv.issue_date == date(2026, 1, 15) and inv.due_date == date(2026, 2, 14)
    assert inv.total.minor == 125010 and inv.open_amount.minor == 125010
    assert inv.total.currency == "USD"
    assert inv.counterparty_id == cp_id("Customer", "58")
    assert inv.terms == PaymentTerms(discount_rate=Decimal("0.02"), discount_days=10, net_days=30)
    assert inv.memo == "Thank you for your business."

    bill = items[item_id("Bill", "25")]
    assert bill.kind is ItemKind.BILL and bill.direction is Direction.PAYABLE
    assert bill.counterparty_id == cp_id("Vendor", "46")
    assert bill.terms == PaymentTerms(discount_rate=None, discount_days=None, net_days=30)
    assert bill.memo == "Unit 4B roof"

    parties = {c.counterparty_id: c.display_name for c in snapshot.counterparties}
    assert parties == {
        cp_id("Customer", "58"): "Acme Property Holdings",
        cp_id("Vendor", "46"): "Fabrikam Roofing",
    }
    (account,) = snapshot.accounts
    assert (account.account_id, account.name, account.account_type) == (
        "35",
        "Operating Checking",
        "Bank",
    )
    assert snapshot.deleted == () and snapshot.closed_item_ids == ()
    # as_of = server time of the first response (Preferences), so CDC from it misses nothing.
    assert snapshot.as_of == datetime(2026, 3, 2, 11, 59, 58, tzinfo=UTC)


def test_home_currency_applies_when_currency_ref_is_absent_and_zero_balances_are_dropped() -> None:
    row = invoice("140")
    del row["CurrencyRef"]
    paid = invoice("141", Balance=Decimal("0"))
    api = full_fetch_api([[row, paid]])
    snapshot = gateway(api).fetch_full(realm_id=REALM, access_token=TOKEN)
    ids = {i.item_id: i for i in snapshot.items}
    assert ids[item_id("Invoice", "140")].total.currency == "USD"
    assert item_id("Invoice", "141") not in ids


def test_unrepresentable_items_are_left_out_without_failing_the_sync(
    caplog: pytest.LogCaptureFixture,
) -> None:
    api = full_fetch_api(
        [[invoice("150", CurrencyRef={"value": "XYZ"}), invoice("151", Balance=Decimal("0.001"))]]
    )
    snapshot = gateway(api).fetch_full(realm_id=REALM, access_token=TOKEN)
    assert {i.source.external_id for i in snapshot.items} == {"25"}
    assert "unsupported currency XYZ" in caplog.text
    assert "excess precision" in caplog.text
    skipped = {(entity, eid): reason for entity, eid, reason in snapshot.skipped}
    assert set(skipped) == {(QboEntity.INVOICE, "150"), (QboEntity.INVOICE, "151")}
    assert "unsupported currency XYZ" in skipped[(QboEntity.INVOICE, "150")]
    assert "excess precision" in skipped[(QboEntity.INVOICE, "151")]


def open_invoices(count: int) -> list[dict[str, Any]]:
    return [
        invoice(str(2000 + i), Balance=Decimal("10.00"), TotalAmt=Decimal("10.00"))
        for i in range(count)
    ]


@pytest.mark.parametrize("paid_between_pages", [1, 49, 50, 120, 999])
def test_invoices_paid_while_paging_never_hide_a_still_open_invoice(
    paid_between_pages: int,
) -> None:
    """Invoices on page 1 are paid (leave ``Balance > '0'``) after page 1 was read. Every later
    row moves back; plain offset paging would skip the rows at the page boundary, and the caller
    would close those still-open invoices."""
    rows = open_invoices(2500)
    still_open = {row["Id"] for row in rows[paid_between_pages:]}

    def pay_after_first_page(page: int, current: list[dict[str, Any]]) -> None:
        if page == 1:
            del current[:paid_between_pages]

    api = full_fetch_table(QueryTable("Invoice", rows, pay_after_first_page))
    snapshot = gateway(api).fetch_full(realm_id=REALM, access_token=TOKEN)

    returned = {i.source.external_id for i in snapshot.items if i.source.external_type == "Invoice"}
    assert still_open <= returned


def test_invoices_paid_on_every_page_never_hide_a_still_open_invoice() -> None:
    rows = open_invoices(4200)
    original = [row["Id"] for row in rows]
    paid: set[str] = set()

    def pay_some_already_read(page: int, current: list[dict[str, Any]]) -> None:
        # Before each later page, pay 70 invoices among those already read.
        if page >= 1:
            victims = [row for row in current if int(row["Id"]) < 2000 + page * 900][:70]
            for row in victims:
                paid.add(row["Id"])
                current.remove(row)

    api = full_fetch_table(QueryTable("Invoice", rows, pay_some_already_read))
    snapshot = gateway(api).fetch_full(realm_id=REALM, access_token=TOKEN)

    returned = {i.source.external_id for i in snapshot.items if i.source.external_type == "Invoice"}
    assert set(original) - paid <= returned
    assert paid  # the scenario did move rows


def test_paging_gives_up_retryably_when_rows_keep_moving() -> None:
    # Paging fails before any row is mapped, so the rows need nothing but an Id.
    rows: list[dict[str, Any]] = [{"Id": str(2000 + i)} for i in range(3000)]
    next_id = iter(range(9000, 100_000))

    def churn(page: int, current: list[dict[str, Any]]) -> None:
        # Before every page, 600 invoices at the front are paid and 600 new ones are issued:
        # more movement than the largest overlap, forever.
        if page >= 1:
            del current[:600]
            current.extend({"Id": str(next(next_id))} for _ in range(600))

    api = full_fetch_table(QueryTable("Invoice", rows, churn))
    with pytest.raises(ProviderError) as info:
        gateway(api).fetch_full(realm_id=REALM, access_token=TOKEN)
    assert info.value.retryable
    assert "kept moving" in str(info.value)


def test_cdc_maps_changes_deletions_and_closures() -> None:
    clock = FixedClock()
    api = company(FakeQboApi()).on(
        "GET", "cdc", raw_response(200, read_testdata_bytes("qbo/cdc_response.json"))
    )
    since = clock.now() - timedelta(days=2)
    snapshot = gateway(api, clock=clock).fetch_changes(
        realm_id=REALM, access_token=TOKEN, changed_since=since
    )
    (request,) = api.matching("GET", "cdc")
    assert request.url.params["entities"] == "Invoice,Bill,Customer,Vendor,Account"
    assert request.url.params["changedSince"] == "2026-02-28T12:00:00Z"
    assert request.url.params["minorversion"] == "75"

    assert snapshot.deleted == ((QboEntity.INVOICE, "129"),)
    assert snapshot.closed_item_ids == (item_id("Invoice", "130"),)
    (open_item,) = snapshot.items
    assert open_item.item_id == item_id("Invoice", "131")
    assert open_item.total.currency == "USD"  # no CurrencyRef -> home currency
    assert open_item.terms == PaymentTerms(None, None, 30)
    assert [c.display_name for c in snapshot.counterparties] == ["Acme Property Holdings"]


def test_cdc_with_no_changes() -> None:
    api = company(FakeQboApi()).on(
        "GET", "cdc", raw_response(200, read_testdata_bytes("qbo/cdc_empty.json"))
    )
    clock = FixedClock()
    snapshot = gateway(api, clock=clock).fetch_changes(
        realm_id=REALM, access_token=TOKEN, changed_since=clock.now() - timedelta(hours=1)
    )
    assert (snapshot.items, snapshot.deleted, snapshot.closed_item_ids) == ((), (), ())


def test_cdc_window_exceeded_is_raised_before_any_request() -> None:
    api = FakeQboApi()
    clock = FixedClock()
    with pytest.raises(ProviderError) as info:
        gateway(api, clock=clock).fetch_changes(
            realm_id=REALM,
            access_token=TOKEN,
            changed_since=clock.now() - timedelta(days=30, seconds=1),
        )
    assert info.value.provider_code == "cdc_window_exceeded"
    assert api.requests == []


def test_cdc_at_the_object_cap_falls_back_per_entity_then_to_queries() -> None:
    clock = FixedClock()
    since = clock.now() - timedelta(days=3)
    many = [
        invoice(str(5000 + i), Balance=Decimal("10.00"), TotalAmt=Decimal("10.00"))
        for i in range(1000)
    ]
    capped = json_response(
        200,
        {"CDCResponse": [{"QueryResponse": [{"Invoice": many}]}], "time": "2026-03-02T04:00:00Z"},
    )

    def per_entity(request: httpx.Request) -> httpx.Response:
        entity = request.url.params["entities"]
        if entity == "Invoice":
            return capped
        rows = {"Customer": [read_testdata("qbo/customer.json")]}.get(entity, [])
        deleted_bill = (
            [{"domain": "QBO", "status": "Deleted", "Id": "24"}] if entity == "Bill" else []
        )
        return json_response(
            200,
            {
                "CDCResponse": [{"QueryResponse": [{entity: rows + deleted_bill}]}],
                "time": "2026-03-02T04:00:00Z",
            },
        )

    api = company(FakeQboApi())
    api.on("GET", "cdc", capped, per_entity)
    api.on("GET", "query:Invoice", query_response("Invoice", [invoice("130")]))
    snapshot = gateway(api, clock=clock).fetch_changes(
        realm_id=REALM, access_token=TOKEN, changed_since=since
    )
    cdc_entities = [r.url.params["entities"] for r in api.matching("GET", "cdc")]
    assert cdc_entities == [
        "Invoice,Bill,Customer,Vendor,Account",
        "Invoice",
        "Bill",
        "Customer",
        "Vendor",
        "Account",
    ]
    (query,) = api.matching("GET", "query:Invoice")
    assert query.url.params["query"] == (
        "SELECT * FROM Invoice WHERE MetaData.LastUpdatedTime >= '2026-02-27T12:00:00Z' "
        "ORDERBY Id STARTPOSITION 1 MAXRESULTS 1000"
    )
    assert [i.source.external_id for i in snapshot.items] == ["130"]
    assert snapshot.deleted == ((QboEntity.BILL, "24"),)
    assert len(snapshot.counterparties) == 1


def test_throttled_request_waits_retry_after() -> None:
    sleep = RecordingSleep()
    api = company(FakeQboApi())
    api.routes[("GET", "query:Preferences")].insert(
        0, lambda _r: json_response(429, {}, headers={"retry-after": "7"})
    )
    api.on("GET", "cdc", raw_response(200, read_testdata_bytes("qbo/cdc_empty.json")))
    clock = FixedClock()
    gateway(api, clock=clock, sleep=sleep).fetch_changes(
        realm_id=REALM, access_token=TOKEN, changed_since=clock.now() - timedelta(hours=1)
    )
    assert sleep.calls == [7.0]
    assert len(api.matching("GET", "query:Preferences")) == 2


def test_throttled_request_without_retry_after_waits_sixty_seconds() -> None:
    sleep = RecordingSleep()
    api = company(FakeQboApi())
    api.routes[("GET", "query:Preferences")].insert(0, lambda _r: json_response(429, {}))
    api.on("GET", "cdc", raw_response(200, read_testdata_bytes("qbo/cdc_empty.json")))
    clock = FixedClock()
    gateway(api, clock=clock, sleep=sleep).fetch_changes(
        realm_id=REALM, access_token=TOKEN, changed_since=clock.now() - timedelta(hours=1)
    )
    assert sleep.calls == [60.0]


def test_persistent_throttling_gives_up_retryably_within_the_budget() -> None:
    sleep = RecordingSleep()
    api = FakeQboApi().on("GET", "query:Preferences", json_response(429, {}))
    clock = FixedClock()
    with pytest.raises(ProviderError) as info:
        gateway(api, clock=clock, sleep=sleep).fetch_full(realm_id=REALM, access_token=TOKEN)
    assert info.value.retryable and info.value.status == 429
    assert sum(sleep.calls) <= 125.0


def test_unauthorized_maps_to_unauthorized_code_for_refresh_and_retry() -> None:
    api = FakeQboApi().on(
        "GET",
        "query:Preferences",
        raw_response(401, read_testdata_bytes("qbo/fault_unauthorized.json")),
    )
    with pytest.raises(ProviderError) as info:
        gateway(api).fetch_full(realm_id=REALM, access_token=TOKEN)
    assert info.value.provider_code == "unauthorized"
    assert not info.value.retryable
    assert len(api.requests) == 1
    assert TOKEN not in str(info.value)


def test_server_errors_are_retried() -> None:
    api = full_fetch_api([[invoice("130")]])
    api.routes[("GET", "query:Invoice")].insert(0, lambda _r: httpx.Response(503))
    snapshot = gateway(api, retry_policy=RetryPolicy(max_attempts=3)).fetch_full(
        realm_id=REALM, access_token=TOKEN
    )
    assert any(i.source.external_id == "130" for i in snapshot.items)


def test_realm_id_must_be_numeric() -> None:
    with pytest.raises(ValueError, match="realm_id"):
        gateway(FakeQboApi()).fetch_full(realm_id="../../evil", access_token=TOKEN)
