"""Azure AI Document Intelligence (v4, api-version 2024-11-30) invoice extraction.

Protocol, as documented for the analyze operation:

1. ``POST {endpoint}/documentintelligence/documentModels/{modelId}:analyze`` with the document
   as ``{"base64Source": ...}`` and the key in ``Ocp-Apim-Subscription-Key``. The service
   answers ``202 Accepted`` with an ``Operation-Location`` header (and possibly ``Retry-After``).
2. ``GET`` that URL until ``status`` is ``succeeded`` or ``failed`` (or ``canceled``).
3. ``analyzeResult.documents[].fields`` holds the extracted fields.

Everything between submission and result is bounded by one overall deadline measured on an
injected monotonic clock; waits go through an injected ``sleep``, so tests run instantly and the
deadline is honoured even when a ``Retry-After`` asks for longer than we have left.

Numbers are decoded as ``Decimal`` (``ledger.integrations.http.decode_json``): a currency amount
never exists as a binary float in this process.

Security: the subscription key is sent only to the configured endpoint. ``Operation-Location``
comes from the server; a URL on another origin is refused rather than followed with the key.
"""

from __future__ import annotations

import base64
import re
import time
from collections.abc import Callable, Mapping
from datetime import date
from decimal import Decimal
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

from ledger.config.settings import AzureDocumentIntelligenceSettings
from ledger.contracts.providers import ExtractionNote, InvoiceExtraction, InvoiceExtractor
from ledger.domain import EvidenceSource, ExtractedValue, Provenance
from ledger.errors import (
    ConfigurationError,
    ExtractionRefused,
    InputError,
    MoneyError,
    ProviderError,
)
from ledger.integrations.http import (
    RETRYABLE_STATUS,
    RetryableResponse,
    Timeouts,
    build_client,
    call_with_retries,
    response_json,
    retry_after_seconds,
)
from ledger.money import DEFAULT_REGISTRY, Money, parse_amount_text

PROVIDER: Final = "azure-document-intelligence"
DEFAULT_DEADLINE_SECONDS: Final = 120.0
MIN_POLL_SECONDS: Final = 1.0
MAX_POLL_SECONDS: Final = 5.0
# Suffix of the pseudo-field that carries an extractor-side validation note for a field. The
# note travels in the extraction itself because ``InvoiceExtraction`` has no notes member; the
# validator reads it and never turns a note into evidence.
# Field mappers emit notes into the value list under "<field>#note"; ``analyze`` moves them into
# ``InvoiceExtraction.notes`` before returning, so no pseudo value leaves the adapter.
_NOTE_SUFFIX: Final = "#note"

# Formats the service accepts for the prebuilt models (Office formats are layout/read only).
SUPPORTED_MEDIA_TYPES: Final = frozenset(
    {
        "application/pdf",
        "image/jpeg",
        "image/png",
        "image/bmp",
        "image/tiff",
        "image/heif",
        "image/heic",
    }
)
# Failed-operation error codes worth retrying later; every other failure is permanent.
_TRANSIENT_CODES: Final = frozenset({"InternalServerError", "ServiceUnavailable", "ServerBusy"})
_TERMINAL_FAILURES: Final = frozenset({"failed", "canceled"})

_AMOUNT_FORMATS: Final = (
    (".", ","),
    (",", "."),
    (",", " "),
    (".", " "),
    (".", "'"),
    (",", ""),
    (".", ""),
)
_CODE_RE: Final = re.compile(r"(?<![A-Za-z])([A-Z]{3})(?![A-Za-z])")


def build_invoice_extractor(
    settings: AzureDocumentIntelligenceSettings,
    *,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
) -> InvoiceExtractor:
    return AzureInvoiceExtractor(
        settings,
        transport=transport,
        sleep=sleep,
        clock=clock,
        deadline_seconds=deadline_seconds,
    )


def _origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    port = parts.port or (443 if scheme == "https" else 80)
    return scheme, (parts.hostname or "").lower(), port


def _decimal(value: object, what: str) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return Decimal(value)
    raise ProviderError(PROVIDER, f"{what} is not a number: {value!r}", retryable=False)


class AzureInvoiceExtractor:
    """Stateless apart from its configuration; safe to share between worker threads."""

    def __init__(
        self,
        settings: AzureDocumentIntelligenceSettings,
        *,
        transport: httpx.BaseTransport | None,
        sleep: Callable[[float], None],
        clock: Callable[[], float],
        deadline_seconds: float,
    ) -> None:
        if deadline_seconds <= 0:
            raise ValueError("deadline_seconds must be positive")
        endpoint = settings.endpoint.rstrip("/")
        scheme, host, _ = _origin(endpoint)
        if scheme != "https" and host not in ("localhost", "127.0.0.1", "::1"):
            raise ConfigurationError(
                "LEDGER_AZURE_DI_ENDPOINT", "must be an https URL; the key is sent with every call"
            )
        self._endpoint = endpoint
        self._origin = _origin(endpoint)
        self._settings = settings
        self._transport = transport
        self._sleep = sleep
        self._clock = clock
        self._deadline_seconds = deadline_seconds

    # -- public ---------------------------------------------------------------------------

    def analyze(self, *, document_id: str, content: bytes, media_type: str) -> InvoiceExtraction:
        if media_type.lower() not in SUPPORTED_MEDIA_TYPES:
            raise InputError(
                f"media type {media_type!r} is not supported for invoice analysis; "
                f"supported: {', '.join(sorted(SUPPORTED_MEDIA_TYPES))}"
            )
        if not content:
            raise InputError("document is empty")
        deadline = self._clock() + self._deadline_seconds
        headers = {"Ocp-Apim-Subscription-Key": self._settings.key.reveal()}
        with build_client(
            transport=self._transport, timeouts=Timeouts(), headers=headers
        ) as client:
            operation_url = self._submit(client, content, deadline)
            result = self._poll(client, operation_url, deadline)
        return self._to_extraction(result, document_id)

    # -- HTTP -----------------------------------------------------------------------------

    def _bounded_sleep(self, seconds: float, deadline: float) -> None:
        if self._clock() + seconds > deadline:
            raise self._deadline_error()
        self._sleep(seconds)

    def _deadline_error(self) -> ProviderError:
        return ProviderError(
            PROVIDER,
            f"analysis did not finish within {self._deadline_seconds:g} s",
            provider_code="deadline_exceeded",
            retryable=True,
        )

    def _send(self, client: httpx.Client, deadline: float, **request: Any) -> httpx.Response:
        """One logical request: transient failures are retried inside the deadline.

        Submission is not idempotent (a second POST is a second billed analysis), so a transport
        failure there is reported, not retried: the request may have been accepted. Only an
        explicit 429/5xx answer, which means the service did not take the document, is retried.
        """
        idempotent = request["method"] == "GET"

        def once() -> httpx.Response:
            if self._clock() >= deadline:
                raise self._deadline_error()
            try:
                response = client.request(**request)
            except httpx.TransportError as exc:
                if idempotent:
                    raise
                raise ProviderError(
                    PROVIDER,
                    f"transport failure while submitting: {type(exc).__name__}",
                    retryable=True,
                ) from None
            if response.status_code in RETRYABLE_STATUS:
                raise RetryableResponse(response)
            return response

        return call_with_retries(
            once,
            provider=PROVIDER,
            sleep=lambda seconds: self._bounded_sleep(seconds, deadline),
        )

    def _http_error(self, response: httpx.Response, what: str) -> ProviderError:
        code: str | None = None
        message = response.reason_phrase
        try:
            body = response_json(response, PROVIDER)
            error = body.get("error") if isinstance(body, Mapping) else None
            if isinstance(error, Mapping):
                code = str(error.get("code")) if error.get("code") is not None else None
                message = str(error.get("message") or message)
        except ProviderError:
            pass
        return ProviderError(
            PROVIDER,
            f"{what} failed with HTTP {response.status_code}"
            + (f" ({code})" if code else "")
            + f": {message}",
            status=response.status_code,
            provider_code=code,
            retryable=response.status_code in RETRYABLE_STATUS,
            request_id=response.headers.get("apim-request-id")
            or response.headers.get("x-ms-request-id"),
        )

    def _submit(self, client: httpx.Client, content: bytes, deadline: float) -> str:
        settings = self._settings
        url = f"{self._endpoint}/documentintelligence/documentModels/{settings.model_id}:analyze"
        response = self._send(
            client,
            deadline,
            method="POST",
            url=url,
            # unicodeCodePoint makes span offsets index Python strings directly.
            params={"api-version": settings.api_version, "stringIndexType": "unicodeCodePoint"},
            json={"base64Source": base64.b64encode(content).decode("ascii")},
        )
        if response.status_code != 202:
            raise self._http_error(response, "submitting the document")
        location = response.headers.get("operation-location")
        if not location:
            raise ProviderError(
                PROVIDER,
                "accepted the document but returned no Operation-Location header",
                status=response.status_code,
            )
        if _origin(location) != self._origin or "/analyzeResults/" not in location:
            raise ProviderError(
                PROVIDER,
                "Operation-Location points outside the configured endpoint; "
                "refusing to send the subscription key there",
                status=response.status_code,
            )
        return str(location)

    def _poll(self, client: httpx.Client, url: str, deadline: float) -> Mapping[str, Any]:
        attempt = 0
        while True:
            response = self._send(client, deadline, method="GET", url=url)
            if response.status_code != 200:
                raise self._http_error(response, "reading the analysis result")
            body = response_json(response, PROVIDER)
            if not isinstance(body, Mapping):
                raise ProviderError(PROVIDER, "analysis result is not a JSON object")
            status = body.get("status")
            if status == "succeeded":
                return body
            if status in _TERMINAL_FAILURES:
                raise self._failed(body, str(status))
            if status not in ("notStarted", "running"):
                raise ProviderError(PROVIDER, f"unexpected operation status {status!r}")
            hinted = retry_after_seconds(response)
            attempt += 1
            delay = (
                max(MIN_POLL_SECONDS, hinted)
                if hinted is not None
                else min(MAX_POLL_SECONDS, MIN_POLL_SECONDS * 1.5 ** (attempt - 1))
            )
            self._bounded_sleep(delay, deadline)

    @staticmethod
    def _failed(body: Mapping[str, Any], status: str) -> ProviderError:
        error = body.get("error")
        code = message = None
        if isinstance(error, Mapping):
            code = str(error["code"]) if error.get("code") is not None else None
            message = str(error["message"]) if error.get("message") is not None else None
        return ProviderError(
            PROVIDER,
            f"analysis {status}"
            + (f" ({code})" if code else "")
            + (f": {message}" if message else ""),
            provider_code=code,
            retryable=code in _TRANSIENT_CODES,
        )

    # -- mapping --------------------------------------------------------------------------

    def _to_extraction(self, body: Mapping[str, Any], document_id: str) -> InvoiceExtraction:
        result = body.get("analyzeResult")
        if not isinstance(result, Mapping):
            raise ProviderError(PROVIDER, "succeeded without an analyzeResult")
        documents = result.get("documents") or []
        if not isinstance(documents, list) or len(documents) != 1:
            count = len(documents) if isinstance(documents, list) else 0
            raise ExtractionRefused(
                "no invoice was recognised in the document"
                if count == 0
                else f"the document contains {count} invoices; split it so each is analysed alone"
            )
        api_version = str(result.get("apiVersion") or self._settings.api_version)
        # The 2024-11-30 result schema reports modelId and apiVersion but no model build
        # identifier; if a later schema adds `modelVersion` it is used, else None (not
        # reported) rather than invented.
        reported = result.get("modelVersion")
        model_version = str(reported) if reported else None
        base = Provenance(
            source=EvidenceSource.DOCUMENT_EXTRACTED,
            extractor=f"azure-di:{self._settings.model_id}",
            extractor_version=f"{api_version}/{model_version or 'unreported'}",
            document_id=document_id,
        )
        fields = documents[0].get("fields") or {}
        values: list[ExtractedValue] = []
        for name in sorted(fields):
            _map_field(name, fields[name], base, values)
        pages = result.get("pages") or []
        return InvoiceExtraction(
            document_id=document_id,
            values=tuple(v for v in values if not v.field.endswith(_NOTE_SUFFIX)),
            raw_model_version=model_version,
            api_version=api_version,
            page_count=len(pages) if isinstance(pages, list) else 0,
            notes=tuple(
                ExtractionNote(v.field.removesuffix(_NOTE_SUFFIX), v.text)
                for v in values
                if v.field.endswith(_NOTE_SUFFIX)
            ),
        )


# --------------------------------------------------------------------------------------------
# Field mapping
# --------------------------------------------------------------------------------------------


def _provenance(field: Mapping[str, Any], base: Provenance) -> Provenance:
    page: int | None = None
    region: tuple[Decimal, ...] = ()
    regions = field.get("boundingRegions") or []
    if regions:
        first = regions[0]
        page = int(first["pageNumber"])
        region = tuple(_decimal(v, "polygon coordinate") for v in first.get("polygon") or [])
    offset = length = None
    spans = field.get("spans") or []
    if spans:
        offset, length = int(spans[0]["offset"]), int(spans[0]["length"])
    confidence = field.get("confidence")
    return Provenance(
        source=base.source,
        extractor=base.extractor,
        extractor_version=base.extractor_version,
        document_id=base.document_id,
        page=page,
        region=region,
        span_offset=offset,
        span_length=length,
        confidence=_decimal(confidence, "confidence") if confidence is not None else None,
    )


def _map_field(
    name: str, field: Mapping[str, Any], base: Provenance, out: list[ExtractedValue]
) -> None:
    kind = field.get("type")
    if kind == "array":
        for index, element in enumerate(field.get("valueArray") or []):
            _map_field(f"{name}[{index}]", element, base, out)
        return
    if kind == "object":
        members = field.get("valueObject") or {}
        for member in sorted(members):
            _map_field(f"{name}.{member}", members[member], base, out)
        return
    provenance = _provenance(field, base)
    content = str(field.get("content") or "")
    if kind == "currency":
        _map_currency(name, field, content, provenance, out)
    elif kind == "date":
        _map_date(name, field, content, provenance, out)
    else:
        text = field.get("valueString")
        if text is None:
            for key in ("valueNumber", "valueInteger", "valueCountryRegion", "valuePhoneNumber"):
                if field.get(key) is not None:
                    text = str(field[key])
                    break
        text = str(text if text is not None else content)
        if text:
            out.append(ExtractedValue(field=name, text=text, provenance=provenance))


def _note(name: str, message: str, provenance: Provenance, out: list[ExtractedValue]) -> None:
    out.append(ExtractedValue(field=f"{name}{_NOTE_SUFFIX}", text=message, provenance=provenance))


def _map_date(
    name: str,
    field: Mapping[str, Any],
    content: str,
    provenance: Provenance,
    out: list[ExtractedValue],
) -> None:
    raw = field.get("valueDate")
    parsed: date | None = None
    if isinstance(raw, str):
        try:
            parsed = date.fromisoformat(raw)
        except ValueError:
            _note(name, f"valueDate {raw!r} is not an ISO date; date not set", provenance, out)
    elif content:
        _note(name, f"no valueDate for text {content!r}; date not set", provenance, out)
    text = content or (raw if isinstance(raw, str) else "")
    if text or parsed is not None:
        out.append(ExtractedValue(field=name, text=text, provenance=provenance, date_value=parsed))


def _content_candidates(content: str, symbol: str | None, code: str | None) -> set[Decimal]:
    """Every exact reading of the printed amount under the common number layouts."""
    cleaned = content.replace("\u00a0", " ").replace("\u202f", " ")
    for token in (symbol, code):
        if token:
            cleaned = re.sub(re.escape(token), "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip()
    found: set[Decimal] = set()
    for decimal_separator, group in _AMOUNT_FORMATS:
        try:
            found.add(
                parse_amount_text(
                    cleaned, decimal_separator=decimal_separator, group_separator=group or None
                )
            )
        except (MoneyError, ValueError):
            continue
    return found


def _map_currency(
    name: str,
    field: Mapping[str, Any],
    content: str,
    provenance: Provenance,
    out: list[ExtractedValue],
) -> None:
    structured = field.get("valueCurrency")
    amount: Decimal | None = None
    code: str | None = None
    symbol: str | None = None
    if isinstance(structured, Mapping):
        if structured.get("amount") is not None:
            amount = _decimal(structured["amount"], f"{name} amount")
        code = structured.get("currencyCode") or None
        symbol = structured.get("currencySymbol") or None
    if code is None:
        in_text = {c for c in _CODE_RE.findall(content) if c in DEFAULT_REGISTRY}
        if len(in_text) == 1:
            code = next(iter(in_text))

    money: Money | None = None
    if amount is None and content:
        # Structured amount missing: fall back to the printed text, but only when exactly one
        # reading exists (1,234 is 1234 or 1.234; guessing would be a silent correction).
        candidates = _content_candidates(content, symbol, code)
        if len(candidates) == 1:
            amount = next(iter(candidates))
        elif candidates:
            _note(name, f"printed amount {content!r} is ambiguous; amount not set", provenance, out)
    elif amount is not None and content:
        candidates = _content_candidates(content, symbol, code)
        if candidates and amount not in candidates:
            readings = ", ".join(sorted(str(c) for c in candidates))
            _note(
                name,
                f"structured amount {amount} disagrees with the printed text {content!r} "
                f"(read as {readings}); the structured amount is kept and flagged",
                provenance,
                out,
            )
    if amount is not None:
        if code is None:
            _note(name, "no currency code reported or printed; amount not set", provenance, out)
        else:
            try:
                money = Money.from_decimal(amount, code)
            except MoneyError as exc:
                _note(
                    name,
                    f"amount {amount} {code} is not representable: {exc.message}",
                    provenance,
                    out,
                )
    if content or money is not None:
        out.append(
            ExtractedValue(
                field=name,
                text=content or (money.format() if money else ""),
                provenance=provenance,
                amount=money,
            )
        )
