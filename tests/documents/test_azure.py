"""The Azure Document Intelligence adapter against a scripted httpx.MockTransport."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal

import httpx
import pytest

from ledger.config.settings import AzureDocumentIntelligenceSettings, Secret
from ledger.contracts.providers import InvoiceExtraction, InvoiceExtractor
from ledger.documents.azure import build_invoice_extractor
from ledger.domain import EvidenceSource
from ledger.errors import ConfigurationError, ExtractionRefused, InputError, ProviderError
from testkit.builders import money

ENDPOINT = "https://di.example.test"
KEY = "test-key-0000"
OPERATION = f"{ENDPOINT}/documentintelligence/documentModels/prebuilt-invoice/analyzeResults/op-1"
SETTINGS = AzureDocumentIntelligenceSettings(endpoint=ENDPOINT, key=Secret(KEY))

RESULT_BODY = """
{
  "status": "succeeded",
  "createdDateTime": "2026-03-02T10:00:00Z",
  "lastUpdatedDateTime": "2026-03-02T10:00:03Z",
  "analyzeResult": {
    "apiVersion": "2024-11-30",
    "modelId": "prebuilt-invoice",
    "stringIndexType": "unicodeCodePoint",
    "content": "Invoice INV-1001 Total $1,250.00",
    "pages": [{"pageNumber": 1}, {"pageNumber": 2}],
    "documents": [{
      "docType": "invoice",
      "fields": {
        "InvoiceId": {
          "type": "string", "valueString": "INV-1001", "content": "INV-1001",
          "boundingRegions": [{"pageNumber": 1,
            "polygon": [1.5, 2.0, 3.25, 2.0, 3.25, 2.5, 1.5, 2.5]}],
          "spans": [{"offset": 8, "length": 8}],
          "confidence": 0.987
        },
        "InvoiceDate": {
          "type": "date", "valueDate": "2026-02-01", "content": "Feb 1, 2026",
          "boundingRegions": [{"pageNumber": 1, "polygon": [1, 1, 2, 1, 2, 2, 1, 2]}],
          "confidence": 0.9
        },
        "InvoiceTotal": {
          "type": "currency",
          "valueCurrency": {"amount": 1250.00, "currencySymbol": "$", "currencyCode": "USD"},
          "content": "$1,250.00",
          "boundingRegions": [{"pageNumber": 2, "polygon": [1, 1, 2, 1, 2, 2, 1, 2]}],
          "spans": [{"offset": 24, "length": 9}],
          "confidence": 0.95
        },
        "CustomerName": {"type": "string", "valueString": "Acme Supply Co",
          "content": "Acme Supply Co"},
        "Items": {
          "type": "array",
          "valueArray": [{
            "type": "object",
            "valueObject": {
              "Description": {"type": "string", "valueString": "Widgets", "content": "Widgets"},
              "Amount": {
                "type": "currency",
                "valueCurrency": {"amount": 1250.00, "currencyCode": "USD"},
                "content": "1,250.00"
              }
            }
          }]
        }
      }
    }]
  }
}
"""


def running(retry_after: str | None = None) -> httpx.Response:
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return httpx.Response(200, json={"status": "running"}, headers=headers)


def succeeded(body: str = RESULT_BODY) -> httpx.Response:
    return httpx.Response(200, content=body.encode(), headers={"content-type": "application/json"})


def accepted(retry_after: str | None = "1", location: str = OPERATION) -> httpx.Response:
    headers = {"Operation-Location": location}
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return httpx.Response(202, headers=headers)


class FakeAzureService:
    """A transport whose responses come from a list; records every request."""

    def __init__(self, post: list[httpx.Response], gets: list[httpx.Response]) -> None:
        self.post = list(post)
        self.gets = list(gets)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        queue = self.post if request.method == "POST" else self.gets
        assert queue, f"unexpected {request.method} {request.url}"
        return queue.pop(0)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


class FakeTime:
    """Monotonic clock that only moves when the injected sleep is called."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def time_() -> FakeTime:
    return FakeTime()


@pytest.fixture
def extractor_for(time_: FakeTime) -> Iterator[Callable[..., InvoiceExtractor]]:
    def make(script: FakeAzureService, deadline: float = 120.0) -> InvoiceExtractor:
        return build_invoice_extractor(
            SETTINGS,
            transport=script.transport,
            sleep=time_.sleep,
            clock=time_.clock,
            deadline_seconds=deadline,
        )

    yield make


def analyze(extractor: InvoiceExtractor, content: bytes = b"%PDF-1.7 test") -> InvoiceExtraction:
    return extractor.analyze(document_id="doc-1", content=content, media_type="application/pdf")


def test_submit_poll_and_map(
    extractor_for: Callable[..., InvoiceExtractor], time_: FakeTime
) -> None:
    script = FakeAzureService([accepted("2")], [running("3"), running(), succeeded()])
    extraction = analyze(extractor_for(script))

    post, *polls = script.requests
    assert post.method == "POST"
    assert post.url.path == "/documentintelligence/documentModels/prebuilt-invoice:analyze"
    assert post.url.params["api-version"] == "2024-11-30"
    assert post.url.params["stringIndexType"] == "unicodeCodePoint"
    assert post.headers["Ocp-Apim-Subscription-Key"] == KEY
    assert json.loads(post.content) == {"base64Source": base64.b64encode(b"%PDF-1.7 test").decode()}
    assert len(polls) == 3
    assert all(r.url.path.endswith("/analyzeResults/op-1") for r in polls)
    assert all(r.headers["Ocp-Apim-Subscription-Key"] == KEY for r in polls)

    values = {v.field: v for v in extraction.values}
    assert extraction.raw_model_version is None
    assert extraction.api_version == "2024-11-30"
    assert extraction.page_count == 2
    assert extraction.document_id == "doc-1"

    ident = values["InvoiceId"]
    assert ident.text == "INV-1001"
    assert ident.provenance.source is EvidenceSource.DOCUMENT_EXTRACTED
    assert ident.provenance.extractor == "azure-di:prebuilt-invoice"
    assert ident.provenance.extractor_version == "2024-11-30/unreported"
    assert ident.provenance.document_id == "doc-1"
    assert ident.provenance.page == 1
    assert ident.provenance.region == (
        Decimal("1.5"),
        Decimal("2.0"),
        Decimal("3.25"),
        Decimal("2.0"),
        Decimal("3.25"),
        Decimal("2.5"),
        Decimal("1.5"),
        Decimal("2.5"),
    )
    assert (ident.provenance.span_offset, ident.provenance.span_length) == (8, 8)
    assert ident.provenance.confidence == Decimal("0.987")
    assert values["InvoiceDate"].date_value == date(2026, 2, 1)
    total = values["InvoiceTotal"]
    assert total.amount == money("1250.00")
    assert total.text == "$1,250.00"
    assert total.provenance.page == 2
    assert values["Items[0].Description"].text == "Widgets"
    assert values["Items[0].Amount"].amount == money("1250.00")
    assert extraction.notes == ()
    assert not [v for v in extraction.values if "#" in v.field]


def test_retry_after_is_honoured_with_a_one_second_floor(
    extractor_for: Callable[..., InvoiceExtractor], time_: FakeTime
) -> None:
    script = FakeAzureService(
        [accepted("2")],
        [running("0"), running("7"), running("2"), succeeded()],
    )
    analyze(extractor_for(script))
    assert time_.slept == [1.0, 7.0, 2.0]


def test_without_retry_after_polling_backs_off_gently(
    extractor_for: Callable[..., InvoiceExtractor], time_: FakeTime
) -> None:
    script = FakeAzureService([accepted(None)], [running()] * 6 + [succeeded()])
    analyze(extractor_for(script))
    assert time_.slept[0] == 1.0
    assert all(1.0 <= s <= 5.0 for s in time_.slept)
    assert time_.slept == sorted(time_.slept)


def test_failed_analysis_raises_provider_error(
    extractor_for: Callable[..., InvoiceExtractor],
) -> None:
    failed = httpx.Response(
        200,
        json={
            "status": "failed",
            "error": {"code": "InvalidContent", "message": "The file is corrupted."},
        },
    )
    with pytest.raises(ProviderError) as raised:
        analyze(extractor_for(FakeAzureService([accepted()], [running(), failed])))
    error = raised.value
    assert error.provider == "azure-document-intelligence"
    assert error.provider_code == "InvalidContent"
    assert error.retryable is False
    assert "The file is corrupted." in str(error)
    assert KEY not in str(error)


def test_transient_failure_is_retryable(extractor_for: Callable[..., InvoiceExtractor]) -> None:
    failed = httpx.Response(
        200, json={"status": "failed", "error": {"code": "ServerBusy", "message": "busy"}}
    )
    with pytest.raises(ProviderError) as raised:
        analyze(extractor_for(FakeAzureService([accepted()], [failed])))
    assert raised.value.retryable is True


def test_deadline_exceeded_while_polling(
    extractor_for: Callable[..., InvoiceExtractor], time_: FakeTime
) -> None:
    script = FakeAzureService([accepted("5")], [running("5")] * 100)
    with pytest.raises(ProviderError) as raised:
        analyze(extractor_for(script, deadline=12.0))
    assert raised.value.provider_code == "deadline_exceeded"
    assert raised.value.retryable is True
    # Slept 5 + 5, then the next 5 s would overrun 12 s: it refuses instead of sleeping.
    assert time_.slept == [5.0, 5.0]


def test_retry_after_beyond_deadline_does_not_sleep(
    extractor_for: Callable[..., InvoiceExtractor], time_: FakeTime
) -> None:
    script = FakeAzureService([accepted("1")], [running("500")])
    with pytest.raises(ProviderError, match="did not finish within 120 s"):
        analyze(extractor_for(script))
    assert time_.slept == []


def test_submission_http_errors(extractor_for: Callable[..., InvoiceExtractor]) -> None:
    bad = httpx.Response(
        400, json={"error": {"code": "InvalidRequest", "message": "Bad document."}}
    )
    with pytest.raises(ProviderError) as raised:
        analyze(extractor_for(FakeAzureService([bad], [])))
    assert raised.value.status == 400
    assert raised.value.provider_code == "InvalidRequest"
    assert raised.value.retryable is False
    unauthorised = httpx.Response(401, json={"error": {"code": "401", "message": "Access denied"}})
    with pytest.raises(ProviderError) as raised:
        analyze(extractor_for(FakeAzureService([unauthorised], [])))
    assert raised.value.status == 401


def test_throttled_submission_is_retried_after_the_hinted_delay(
    extractor_for: Callable[..., InvoiceExtractor], time_: FakeTime
) -> None:
    throttled = httpx.Response(429, headers={"Retry-After": "4"})
    script = FakeAzureService([throttled, accepted()], [succeeded()])
    extraction = analyze(extractor_for(script))
    assert extraction.page_count == 2
    assert time_.slept[0] >= 4.0
    assert [r.method for r in script.requests] == ["POST", "POST", "GET"]


def test_transport_failure_on_submit_is_not_retried(
    extractor_for: Callable[..., InvoiceExtractor],
) -> None:
    calls: list[str] = []

    def boom(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        raise httpx.ReadTimeout("slow", request=request)

    extractor = build_invoice_extractor(
        SETTINGS, transport=httpx.MockTransport(boom), sleep=lambda _s: None
    )
    with pytest.raises(ProviderError) as raised:
        analyze(extractor)
    assert raised.value.retryable is True
    assert calls == ["POST"]  # a second POST could be a second billed analysis


def test_transport_failure_while_polling_is_retried(
    extractor_for: Callable[..., InvoiceExtractor], time_: FakeTime
) -> None:
    state = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return accepted()
        state["n"] += 1
        if state["n"] == 1:
            raise httpx.ConnectError("reset", request=request)
        return succeeded()

    extractor = build_invoice_extractor(
        SETTINGS,
        transport=httpx.MockTransport(flaky),
        sleep=time_.sleep,
        clock=time_.clock,
    )
    assert analyze(extractor).page_count == 2
    assert state["n"] == 2


def test_operation_location_on_another_host_is_refused(
    extractor_for: Callable[..., InvoiceExtractor],
) -> None:
    evil = "https://elsewhere.example.test/documentintelligence/x/analyzeResults/op-1"
    script = FakeAzureService([accepted(location=evil)], [])
    with pytest.raises(ProviderError, match="outside the configured endpoint"):
        analyze(extractor_for(script))
    assert [r.method for r in script.requests] == ["POST"]


def test_missing_operation_location(extractor_for: Callable[..., InvoiceExtractor]) -> None:
    with pytest.raises(ProviderError, match="no Operation-Location"):
        analyze(extractor_for(FakeAzureService([httpx.Response(202)], [])))


def test_no_invoice_recognised_is_a_refusal(extractor_for: Callable[..., InvoiceExtractor]) -> None:
    empty = json.dumps({"status": "succeeded", "analyzeResult": {"documents": [], "pages": []}})
    with pytest.raises(ExtractionRefused, match="no invoice"):
        analyze(extractor_for(FakeAzureService([accepted()], [succeeded(empty)])))


def test_several_invoices_in_one_file_are_refused(
    extractor_for: Callable[..., InvoiceExtractor],
) -> None:
    two = json.dumps(
        {
            "status": "succeeded",
            "analyzeResult": {"documents": [{"fields": {}}, {"fields": {}}], "pages": []},
        }
    )
    with pytest.raises(ExtractionRefused, match="2 invoices"):
        analyze(extractor_for(FakeAzureService([accepted()], [succeeded(two)])))


def test_amount_disagreeing_with_printed_text_is_kept_and_flagged(
    extractor_for: Callable[..., InvoiceExtractor],
) -> None:
    body = RESULT_BODY.replace(
        '"amount": 1250.00, "currencySymbol"', '"amount": 1205.00, "currencySymbol"'
    )
    extraction = analyze(extractor_for(FakeAzureService([accepted()], [succeeded(body)])))
    values = {v.field: v for v in extraction.values}
    # Never silently corrected: the structured amount stays, and a note says they disagree.
    assert values["InvoiceTotal"].amount == money("1205.00")
    (note,) = [n for n in extraction.notes if n.field == "InvoiceTotal"]
    assert "1205.00" in note.message
    assert "disagrees" in note.message
    assert "1250.00" in note.message


def test_unrepresentable_amount_has_no_money_and_a_note(
    extractor_for: Callable[..., InvoiceExtractor],
) -> None:
    body = RESULT_BODY.replace(
        '"amount": 1250.00, "currencySymbol"', '"amount": 1250.005, "currencySymbol"'
    )
    extraction = analyze(extractor_for(FakeAzureService([accepted()], [succeeded(body)])))
    values = {v.field: v for v in extraction.values}
    assert values["InvoiceTotal"].amount is None
    notes = {n.field: n.message for n in extraction.notes}
    assert "not representable" in notes["InvoiceTotal"]


def test_currency_code_is_taken_from_the_printed_text_only_when_unambiguous(
    extractor_for: Callable[..., InvoiceExtractor],
) -> None:
    body = json.dumps(
        {
            "status": "succeeded",
            "analyzeResult": {
                "documents": [
                    {
                        "fields": {
                            "InvoiceTotal": {
                                "type": "currency",
                                "valueCurrency": {"amount": 10},
                                "content": "EUR 10.00",
                            },
                            "SubTotal": {
                                "type": "currency",
                                "valueCurrency": {"amount": 10},
                                "content": "10.00",
                            },
                        }
                    }
                ],
                "pages": [],
            },
        }
    )
    extraction = analyze(extractor_for(FakeAzureService([accepted()], [succeeded(body)])))
    values = {v.field: v for v in extraction.values}
    assert values["InvoiceTotal"].amount == money("10.00", "EUR")
    assert values["SubTotal"].amount is None
    assert "no currency code" in {n.field: n.message for n in extraction.notes}["SubTotal"]


def test_rejects_unsupported_media_and_empty_content(
    extractor_for: Callable[..., InvoiceExtractor],
) -> None:
    extractor = extractor_for(FakeAzureService([], []))
    with pytest.raises(InputError, match="not supported"):
        extractor.analyze(document_id="d", content=b"x", media_type="text/plain")
    with pytest.raises(InputError, match="empty"):
        extractor.analyze(document_id="d", content=b"", media_type="application/pdf")


def test_plain_http_endpoint_is_refused() -> None:
    insecure = AzureDocumentIntelligenceSettings(endpoint="http://di.example.test", key=Secret(KEY))
    with pytest.raises(ConfigurationError):
        build_invoice_extractor(insecure)


def test_key_is_not_in_repr_of_settings_or_errors() -> None:
    assert KEY not in repr(SETTINGS)
