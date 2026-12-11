"""QuickBooks Online write-back: re-read before posting, stale detection, idempotent requestid."""

from __future__ import annotations

import copy
import json
import re
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest

from integrations.fakes import (
    REALM,
    FakeQboApi,
    json_response,
    qbo_settings,
    query_response,
    raw_response,
    read_testdata,
    read_testdata_bytes,
)
from ledger.contracts.providers import PostingKind, PostingLine, PostingRequest
from ledger.errors import IntegrationUnavailable, ProviderError
from ledger.integrations.http import RetryPolicy
from ledger.integrations.qbo import QboHttpGateway
from ledger.money import Money
from testkit.clock import FixedClock

TOKEN = "AT-test"
REQUEST_ID = "ldg-" + "0123456789abcdef0123456789abcdef01234567"


def usd(text: str) -> Money:
    return Money.from_decimal(Decimal(text), "USD")


def gateway(api: FakeQboApi, **settings: Any) -> QboHttpGateway:
    return QboHttpGateway(
        qbo_settings(**settings),
        clock=FixedClock(),
        transport=api.transport(),
        sleep=lambda _: None,
        jitter=lambda: 1.0,
        monotonic=lambda: 0.0,
        retry_policy=RetryPolicy(max_attempts=3),
    )


def receive_payment(**overrides: Any) -> PostingRequest:
    values: dict[str, Any] = {
        "kind": PostingKind.RECEIVE_PAYMENT,
        "request_id": REQUEST_ID,
        "party_external_id": "58",
        "bank_account_external_id": "35",
        "txn_date": date(2026, 2, 27),
        "total": usd("1250.10"),
        "lines": (
            PostingLine(
                item_external_id="130",
                expected_sync_token="st3",
                expected_open_balance=usd("1250.10"),
                amount=usd("1250.10"),
            ),
        ),
        "private_note": "ledger proposal prop_0123",
    }
    values.update(overrides)
    return PostingRequest(**values)


def invoice_read(**overrides: Any) -> httpx.Response:
    raw = copy.deepcopy(read_testdata("qbo/invoice.json"))
    raw.update(overrides)
    return json_response(200, {"Invoice": raw, "time": "2026-03-02T04:01:00.000-08:00"})


def with_preferences(
    api: FakeQboApi, *, multi_currency: bool = False, payments: bool = True
) -> FakeQboApi:
    """Company preferences and, unless ``payments=False``, an empty search for earlier payments
    (made whenever the re-read finds a difference)."""
    prefs = read_testdata("qbo/preferences.json")["QueryResponse"]["Preferences"][0]
    prefs["CurrencyPrefs"]["MultiCurrencyEnabled"] = multi_currency
    api.on("GET", "query:Preferences", query_response("Preferences", [prefs]))
    if payments:
        api.on("GET", "query:Payment", query_response("Payment", []))
        api.on("GET", "query:BillPayment", query_response("BillPayment", []))
    return api


def test_posts_a_payment_after_re_reading_the_invoice() -> None:
    api = with_preferences(FakeQboApi())
    api.on("GET", "invoice/130", invoice_read())
    api.on("POST", "payment", raw_response(200, read_testdata_bytes("qbo/payment_created.json")))

    result = gateway(api).post(realm_id=REALM, access_token=TOKEN, request=receive_payment())

    assert (result.outcome, result.external_id) == ("posted", "190")
    (read,) = api.matching("GET", "invoice/130")
    (write,) = api.matching("POST", "payment")
    assert api.requests.index(read) < api.requests.index(write)
    assert write.url.params["requestid"] == REQUEST_ID
    assert write.url.params["minorversion"] == "75"
    assert write.headers["content-type"] == "application/json"
    # Amounts leave as exact JSON numbers.
    assert b'"TotalAmt":1250.10' in write.content
    assert json.loads(write.content, parse_float=Decimal) == {
        "CustomerRef": {"value": "58"},
        "TotalAmt": Decimal("1250.10"),
        "TxnDate": "2026-02-27",
        # The request marker lets a later attempt recognise this payment.
        "PrivateNote": f"ledger proposal prop_0123 (ledger requestid {REQUEST_ID})",
        "Line": [
            {"Amount": Decimal("1250.10"), "LinkedTxn": [{"TxnId": "130", "TxnType": "Invoice"}]}
        ],
        "DepositToAccountRef": {"value": "35"},
    }


def test_posts_a_bill_payment_by_check() -> None:
    api = with_preferences(FakeQboApi(), multi_currency=True)
    api.on("GET", "bill/25", json_response(200, {"Bill": read_testdata("qbo/bill.json")}))
    api.on(
        "POST",
        "billpayment",
        raw_response(200, read_testdata_bytes("qbo/billpayment_created.json")),
    )
    request = PostingRequest(
        kind=PostingKind.BILL_PAYMENT,
        request_id=REQUEST_ID,
        party_external_id="46",
        bank_account_external_id="35",
        txn_date=date(2026, 3, 1),
        total=usd("2400.00"),
        lines=(PostingLine("25", "2", usd("2400.00"), usd("2400.00")),),
        private_note="ledger proposal prop_0123",
    )
    result = gateway(api).post(realm_id=REALM, access_token=TOKEN, request=request)
    assert (result.outcome, result.external_id) == ("posted", "236")
    body = json.loads(api.matching("POST", "billpayment")[0].content, parse_float=Decimal)
    assert body["VendorRef"] == {"value": "46"}
    assert body["PayType"] == "Check"
    assert body["CheckPayment"] == {"BankAccountRef": {"value": "35"}}
    assert body["Line"][0]["LinkedTxn"] == [{"TxnId": "25", "TxnType": "Bill"}]
    assert body["CurrencyRef"] == {"value": "USD"}  # required when multicurrency is enabled


def test_sync_token_change_is_stale_and_nothing_is_written() -> None:
    api = with_preferences(FakeQboApi()).on("GET", "invoice/130", invoice_read(SyncToken="4"))
    result = gateway(api).post(realm_id=REALM, access_token=TOKEN, request=receive_payment())
    assert result.outcome == "stale" and result.external_id is None
    assert "SyncToken is '4'" in result.detail
    assert api.matching("POST", "payment") == []


def test_balance_change_is_stale_and_nothing_is_written() -> None:
    api = with_preferences(FakeQboApi()).on(
        "GET", "invoice/130", invoice_read(Balance=Decimal("1000.00"))
    )
    result = gateway(api).post(realm_id=REALM, access_token=TOKEN, request=receive_payment())
    assert result.outcome == "stale"
    assert "open balance is 1000.00 USD" in result.detail
    assert "below the amount" in result.detail
    assert api.matching("POST", "payment") == []


def test_balance_not_equal_to_approved_open_balance_is_stale_even_if_sufficient() -> None:
    api = with_preferences(FakeQboApi()).on(
        "GET", "invoice/130", invoice_read(Balance=Decimal("1250.11"), TotalAmt=Decimal("1300.00"))
    )
    result = gateway(api).post(realm_id=REALM, access_token=TOKEN, request=receive_payment())
    assert result.outcome == "stale"
    assert api.matching("POST", "payment") == []


def test_any_stale_line_blocks_the_whole_posting() -> None:
    api = with_preferences(FakeQboApi())
    api.on("GET", "invoice/130", invoice_read())
    api.on(
        "GET",
        "invoice/131",
        raw_response(400, read_testdata_bytes("qbo/fault_object_not_found.json")),
    )
    request = receive_payment(
        total=usd("1300.10"),
        lines=(
            PostingLine("130", "st3", usd("1250.10"), usd("1250.10")),
            PostingLine("131", "st0", usd("50.00"), usd("50.00")),
        ),
    )
    result = gateway(api).post(realm_id=REALM, access_token=TOKEN, request=request)
    assert result.outcome == "stale"
    assert "Invoice 131 no longer exists" in result.detail
    assert api.matching("POST", "payment") == []


def test_item_of_another_customer_is_stale() -> None:
    api = with_preferences(FakeQboApi()).on(
        "GET", "invoice/130", invoice_read(CustomerRef={"value": "99"})
    )
    result = gateway(api).post(realm_id=REALM, access_token=TOKEN, request=receive_payment())
    assert result.outcome == "stale" and "different customer" in result.detail


def test_stale_object_fault_on_write_is_stale() -> None:
    api = with_preferences(FakeQboApi())
    api.on("GET", "invoice/130", invoice_read())
    api.on("POST", "payment", raw_response(400, read_testdata_bytes("qbo/fault_stale_object.json")))
    result = gateway(api).post(realm_id=REALM, access_token=TOKEN, request=receive_payment())
    assert result.outcome == "stale"
    assert "stale object" in result.detail


def test_retries_reuse_the_same_requestid() -> None:
    api = with_preferences(FakeQboApi())
    api.on("GET", "invoice/130", invoice_read())
    api.on(
        "POST",
        "payment",
        httpx.Response(503),
        raw_response(200, read_testdata_bytes("qbo/payment_created.json")),
    )
    result = gateway(api).post(realm_id=REALM, access_token=TOKEN, request=receive_payment())
    assert result.external_id == "190"
    writes = api.matching("POST", "payment")
    assert [w.url.params["requestid"] for w in writes] == [REQUEST_ID, REQUEST_ID]
    assert writes[0].content == writes[1].content


class FakeQboCompany:
    """A QuickBooks company as far as write-back sees it: Invoices/Bills whose SyncToken and
    Balance change when a payment is applied, payments created once per ``requestid`` (the
    documented deduplication), and the payment query by ``TxnDate``.

    ``lose_next_responses`` makes the next POSTs take effect in QuickBooks while their responses
    never arrive (a read timeout after the request was processed)."""

    def __init__(self, *, kind: PostingKind = PostingKind.RECEIVE_PAYMENT) -> None:
        self.kind = kind
        self.linked = "Invoice" if kind is PostingKind.RECEIVE_PAYMENT else "Bill"
        self.result = "Payment" if kind is PostingKind.RECEIVE_PAYMENT else "BillPayment"
        source = "qbo/invoice.json" if kind is PostingKind.RECEIVE_PAYMENT else "qbo/bill.json"
        self.items: dict[str, dict[str, Any]] = {}
        item = copy.deepcopy(read_testdata(source))
        self.items[item["Id"]] = item
        self.payments: dict[str, dict[str, Any]] = {}  # Id -> payment
        self.by_request: dict[str, str] = {}  # requestid -> payment Id
        self.lose_next_responses = 0
        self.api = with_preferences(FakeQboApi(), payments=False)
        path = "invoice" if kind is PostingKind.RECEIVE_PAYMENT else "bill"
        for item_id in self.items:
            self.api.on("GET", f"{path}/{item_id}", self._read(item_id))
        self.api.on("POST", self.result.lower(), self._create)
        self.api.on("GET", f"query:{self.result}", self._query)

    def _read(self, item_id: str) -> Any:
        def read(_request: httpx.Request) -> httpx.Response:
            return json_response(200, {self.linked: self.items[item_id]})

        return read

    def _create(self, request: httpx.Request) -> httpx.Response:
        rid = request.url.params["requestid"]
        if rid not in self.by_request:
            body = json.loads(request.content, parse_float=Decimal)
            payment_id = str(190 + len(self.payments))
            for line in body["Line"]:
                for link in line["LinkedTxn"]:
                    item = self.items[link["TxnId"]]
                    item["Balance"] -= line["Amount"]
                    item["SyncToken"] = str(int(item["SyncToken"]) + 1)
                    item["LinkedTxn"].append({"TxnId": payment_id, "TxnType": self.result})
            self.payments[payment_id] = {**body, "Id": payment_id, "SyncToken": "0"}
            self.by_request[rid] = payment_id
        if self.lose_next_responses:
            self.lose_next_responses -= 1
            raise httpx.ReadTimeout("response lost", request=request)
        return json_response(200, {self.result: self.payments[self.by_request[rid]]})

    def _query(self, request: httpx.Request) -> httpx.Response:
        statement = request.url.params["query"]
        match = re.search(r"TxnDate = '([0-9-]+)'", statement)
        assert match is not None, statement
        assert " ORDERBY Id " in statement
        rows = [p for p in self.payments.values() if p["TxnDate"] == match.group(1)]
        return query_response(self.result, rows)

    def edit(self, item_id: str, **fields: Any) -> None:
        """A change made by someone else in QuickBooks."""
        item = self.items[item_id]
        item.update(fields)
        item["SyncToken"] = str(int(item["SyncToken"]) + 1)


def test_retry_after_an_accepted_post_whose_response_was_lost_reports_the_existing_payment() -> (
    None
):
    """The POST reaches QuickBooks but every response is lost, so the job is re-queued. By the
    next attempt the invoice shows the payment (new SyncToken, lower Balance); that difference is
    this request's own effect, not a stale approval."""
    company = FakeQboCompany()
    company.lose_next_responses = 3  # every attempt of the first call
    gw = gateway(company.api)

    with pytest.raises(ProviderError) as info:
        gw.post(realm_id=REALM, access_token=TOKEN, request=receive_payment())
    assert info.value.retryable
    assert list(company.payments) == ["190"]  # QuickBooks holds the payment
    assert company.items["130"]["SyncToken"] == "4"
    assert company.items["130"]["Balance"] == Decimal("0.00")

    second = gw.post(realm_id=REALM, access_token=TOKEN, request=receive_payment())

    assert (second.outcome, second.external_id) == ("posted", "190")
    assert "created by an earlier attempt" in second.detail
    assert "changed in QuickBooks" not in second.detail
    assert list(company.payments) == ["190"]
    # The second call wrote nothing: three POST attempts, all from the first call.
    assert len(company.api.matching("POST", "payment")) == 3


def test_retry_after_the_outcome_was_not_stored_reports_the_existing_payment() -> None:
    """The POST succeeded and the response arrived, but the worker died before storing it."""
    company = FakeQboCompany()
    gw = gateway(company.api)
    first = gw.post(realm_id=REALM, access_token=TOKEN, request=receive_payment())
    assert (first.outcome, first.external_id) == ("posted", "190")

    again = gw.post(realm_id=REALM, access_token=TOKEN, request=receive_payment())

    assert (again.outcome, again.external_id) == ("posted", "190")
    assert len(company.api.matching("POST", "payment")) == 1
    assert len(company.payments) == 1


def test_bill_payment_retry_after_a_lost_response_reports_the_existing_bill_payment() -> None:
    company = FakeQboCompany(kind=PostingKind.BILL_PAYMENT)
    request = PostingRequest(
        kind=PostingKind.BILL_PAYMENT,
        request_id=REQUEST_ID,
        party_external_id="46",
        bank_account_external_id="35",
        txn_date=date(2026, 3, 1),
        total=usd("2400.00"),
        lines=(PostingLine("25", "st2", usd("2400.00"), usd("2400.00")),),
        private_note="ledger proposal prop_0456",
    )
    company.lose_next_responses = 3
    gw = gateway(company.api)
    with pytest.raises(ProviderError):
        gw.post(realm_id=REALM, access_token=TOKEN, request=request)

    result = gw.post(realm_id=REALM, access_token=TOKEN, request=request)

    assert (result.outcome, result.external_id) == ("posted", "190")
    assert len(company.payments) == 1


def test_another_requests_payment_on_the_same_day_does_not_count_as_this_one() -> None:
    company = FakeQboCompany()
    gw = gateway(company.api)
    other = "ldg-" + "f" * 40
    # Another proposal's payment for the same invoice, same date: the invoice changed, but not
    # through this request.
    gw.post(realm_id=REALM, access_token=TOKEN, request=receive_payment(request_id=other))

    result = gw.post(realm_id=REALM, access_token=TOKEN, request=receive_payment())

    assert result.outcome == "stale" and result.external_id is None
    assert "SyncToken is '4'" in result.detail
    assert len(company.payments) == 1


def test_request_marker_does_not_match_a_longer_request_id() -> None:
    company = FakeQboCompany()
    gw = gateway(company.api)
    gw.post(
        realm_id=REALM, access_token=TOKEN, request=receive_payment(request_id=REQUEST_ID + "9")
    )
    result = gw.post(realm_id=REALM, access_token=TOKEN, request=receive_payment())
    assert result.outcome == "stale"


def test_a_change_by_someone_else_is_stale_after_finding_no_earlier_payment() -> None:
    company = FakeQboCompany()
    company.edit("130", Balance=Decimal("1000.00"))
    result = gateway(company.api).post(
        realm_id=REALM, access_token=TOKEN, request=receive_payment()
    )
    assert result.outcome == "stale"
    assert "open balance is 1000.00 USD" in result.detail
    assert len(company.api.matching("GET", "query:Payment")) == 1
    assert company.api.matching("POST", "payment") == []


def test_earlier_payment_edited_in_quickbooks_is_still_reported_as_posted() -> None:
    """The payment exists and carries this request's marker; reporting it as stale would invite
    a duplicate. The edit is named in the detail for the reviewer."""
    company = FakeQboCompany()
    gw = gateway(company.api)
    gw.post(realm_id=REALM, access_token=TOKEN, request=receive_payment())
    company.payments["190"]["TotalAmt"] = Decimal("1200.00")
    result = gw.post(realm_id=REALM, access_token=TOKEN, request=receive_payment())
    assert (result.outcome, result.external_id) == ("posted", "190")
    assert "changed in QuickBooks since: TotalAmt is 1200.00 USD" in result.detail


def test_failure_of_the_earlier_payment_search_is_not_read_as_not_found() -> None:
    api = with_preferences(FakeQboApi(), payments=False)
    api.on("GET", "invoice/130", invoice_read(SyncToken="4", Balance=Decimal("0")))
    api.on("GET", "query:Payment", httpx.Response(503))
    with pytest.raises(ProviderError) as info:
        gateway(api).post(realm_id=REALM, access_token=TOKEN, request=receive_payment())
    assert info.value.retryable
    assert api.matching("POST", "payment") == []


def test_writeback_disabled_refuses_without_any_request() -> None:
    api = FakeQboApi()
    with pytest.raises(IntegrationUnavailable, match="LEDGER_QBO_WRITEBACK_ENABLED"):
        gateway(api, writeback_enabled=False).post(
            realm_id=REALM, access_token=TOKEN, request=receive_payment()
        )
    assert api.requests == []


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"total": usd("1250.11")}, "sum exactly"),
        ({"request_id": "x" * 51}, "request_id"),
        ({"lines": ()}, "at least one line"),
        ({"private_note": "n" * 4001}, "private_note"),
        # The note plus the request marker must fit QuickBooks' limit.
        ({"private_note": "n" * 3960}, "private_note"),
        (
            {
                "total": Money.from_decimal(Decimal("1250.10"), "EUR"),
            },
            "currency",
        ),
    ],
)
def test_malformed_requests_are_rejected_before_any_request(
    overrides: dict[str, Any], message: str
) -> None:
    api = FakeQboApi()
    with pytest.raises(ValueError, match=message):
        gateway(api).post(realm_id=REALM, access_token=TOKEN, request=receive_payment(**overrides))
    assert api.requests == []


def test_other_faults_on_write_propagate() -> None:
    api = with_preferences(FakeQboApi())
    api.on("GET", "invoice/130", invoice_read())
    api.on(
        "POST",
        "payment",
        json_response(
            400,
            {
                "Fault": {
                    "Error": [{"Message": "Business Validation Error", "code": "6000"}],
                    "type": "ValidationFault",
                }
            },
        ),
    )
    with pytest.raises(ProviderError) as info:
        gateway(api).post(realm_id=REALM, access_token=TOKEN, request=receive_payment())
    assert info.value.provider_code == "6000"
    assert not info.value.retryable
