"""QuickBooks Online Accounting API transport.

Every request:

* goes to ``/v3/company/{realmId}/...`` with ``minorversion`` set (the configured minor version;
  Intuit discontinued 1-74) and ``Accept: application/json``;
* is paced per realm by ``SlidingWindowLimiter`` before it is sent;
* on HTTP 429 waits ``Retry-After`` (or Intuit's recommended 60 s when absent) and retries within
  the bounded policy; 5xx responses and transport errors are retried as well. This is safe
  because reads are idempotent and the only writes carry a ``requestid`` that QuickBooks uses to
  deduplicate (the same id is re-sent on every retry);
* maps 401 to ``ProviderError(provider_code="unauthorized")`` so the caller refreshes the access
  token and retries once; maps a ``Fault`` body to ``ProviderError`` with the first error's code
  (e.g. ``"5010"`` stale object, ``"610"`` object not found).

Amounts in responses are decoded as ``Decimal``. Request bodies are encoded by ``dumps_exact`` so
amounts leave as exact JSON numbers.
"""

from __future__ import annotations

import json
import random
import time
from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any, Final
from urllib.parse import quote

import httpx

from ledger.config.settings import QboSettings
from ledger.errors import ProviderError
from ledger.integrations.http import (
    RetryableResponse,
    RetryPolicy,
    Timeouts,
    build_client,
    call_with_retries,
    decode_json,
)
from ledger.integrations.qbo.throttle import SlidingWindowLimiter

PROVIDER: Final = "qbo"
THROTTLE_DEFAULT_WAIT: Final = 60  # seconds; Intuit's guidance when no Retry-After is given
MAX_RESULTS: Final = 1000  # QuickBooks query page size limit
PAGE_OVERLAP: Final = 50  # rows re-read at each page boundary (see ``query_all``)
_MAX_PAGES: Final = 10_000
_MAX_REWINDS: Final = 20
_MAX_MESSAGE: Final = 300


def dumps_exact(value: Any) -> bytes:
    """JSON encoding in which ``Decimal`` becomes an exact JSON number (never a float)."""

    def encode(item: Any) -> str:
        if item is None:
            return "null"
        if isinstance(item, bool):
            return "true" if item else "false"
        if isinstance(item, int):
            return str(item)
        if isinstance(item, Decimal):
            if not item.is_finite():
                raise ValueError("non-finite Decimal in request body")
            return format(item, "f")
        if isinstance(item, str):
            return json.dumps(item, ensure_ascii=False)
        if isinstance(item, Mapping):
            parts = []
            for key, element in item.items():
                if not isinstance(key, str):
                    raise TypeError("JSON object keys must be str")
                parts.append(json.dumps(key, ensure_ascii=False) + ":" + encode(element))
            return "{" + ",".join(parts) + "}"
        if isinstance(item, list | tuple):
            return "[" + ",".join(encode(element) for element in item) + "]"
        raise TypeError(f"{type(item).__name__} is not encodable in a request body")

    return encode(value).encode("utf-8")


def _fault(data: object) -> tuple[str | None, str]:
    """(code, message) of the first error in a ``Fault`` body (either key casing)."""
    if not isinstance(data, Mapping):
        return None, ""
    fault = data.get("Fault") or data.get("fault")
    if not isinstance(fault, Mapping):
        return None, ""
    errors = fault.get("Error") or fault.get("error")
    if not isinstance(errors, list) or not errors or not isinstance(errors[0], Mapping):
        return None, str(fault.get("type") or "")
    first = errors[0]
    code = first.get("code")
    message = first.get("Message") or first.get("message") or ""
    detail = first.get("Detail") or first.get("detail") or ""
    text = f"{fault.get('type') or 'Fault'}: {message}" + (f" ({detail})" if detail else "")
    return (str(code) if code is not None else None), text[:_MAX_MESSAGE]


def qbo_error(response: httpx.Response) -> ProviderError:
    request_id = response.headers.get("intuit_tid")
    status = response.status_code
    try:
        data = decode_json(response.content)
    except ValueError:
        data = None
    if status == 401:
        return ProviderError(
            PROVIDER,
            "access token rejected (HTTP 401); refresh and retry once",
            status=status,
            provider_code="unauthorized",
            request_id=request_id,
        )
    code, message = _fault(data)
    if status == 403:
        return ProviderError(
            PROVIDER,
            f"forbidden (HTTP 403): {message}",
            status=status,
            provider_code="forbidden",
            request_id=request_id,
        )
    return ProviderError(
        PROVIDER,
        message or f"HTTP {status}",
        status=status,
        provider_code=code,
        retryable=status == 429 or status >= 500,
        request_id=request_id,
    )


class QboApiClient:
    def __init__(
        self,
        settings: QboSettings,
        *,
        limiter: SlidingWindowLimiter,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
        policy: RetryPolicy | None = None,
    ) -> None:
        self._settings = settings
        self._limiter = limiter
        self._http = build_client(
            base_url=settings.api_base_url,
            # Intuit times requests out at 45 s server-side.
            timeouts=Timeouts(connect=5.0, read=50.0, write=30.0, pool=5.0),
            transport=transport,
            headers={"Accept": "application/json"},
        )
        self._sleep = sleep
        self._jitter = jitter
        # Room for two 60-second throttle waits before the job is re-queued instead.
        self._policy = policy or RetryPolicy(
            max_attempts=4, base_delay=1.0, max_delay=60.0, max_total_delay=125.0
        )

    def close(self) -> None:
        self._http.close()

    def request(
        self,
        method: str,
        realm_id: str,
        access_token: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        body: Any = None,
    ) -> dict[str, Any]:
        if not realm_id.isdigit():
            raise ValueError("realm_id must be the numeric QuickBooks company id")
        url = f"/v3/company/{realm_id}/{quote(path, safe='/')}"
        query = {**(params or {}), "minorversion": str(self._settings.minor_version)}
        content = dumps_exact(body) if body is not None else None
        headers = {"Authorization": f"Bearer {access_token}"}
        if content is not None:
            headers["Content-Type"] = "application/json"

        def attempt() -> dict[str, Any]:
            self._limiter.acquire(realm_id)
            response = self._http.request(
                method, url, params=query, content=content, headers=headers
            )
            if response.status_code == 429:
                if response.headers.get("retry-after") is None:
                    response = httpx.Response(
                        429,
                        headers={"retry-after": str(THROTTLE_DEFAULT_WAIT)},
                        request=response.request,
                    )
                raise RetryableResponse(response)
            if response.status_code >= 500:
                raise RetryableResponse(response)
            if not response.is_success:
                raise qbo_error(response)
            try:
                data = decode_json(response.content)
            except ValueError:
                raise ProviderError(
                    PROVIDER, f"{path}: response is not JSON", status=response.status_code
                ) from None
            if not isinstance(data, dict):
                raise ProviderError(PROVIDER, f"{path}: expected a JSON object")
            code, message = _fault(data)
            if code is not None or message:
                raise ProviderError(
                    PROVIDER,
                    message or "Fault in a successful response",
                    status=response.status_code,
                    provider_code=code,
                    request_id=response.headers.get("intuit_tid"),
                )
            return data

        return call_with_retries(
            attempt, provider=PROVIDER, policy=self._policy, sleep=self._sleep, jitter=self._jitter
        )

    def get(
        self, realm_id: str, access_token: str, path: str, params: Mapping[str, str] | None = None
    ) -> dict[str, Any]:
        return self.request("GET", realm_id, access_token, path, params=params)

    def query_all(
        self,
        realm_id: str,
        access_token: str,
        entity: str,
        where: str | None = None,
        *,
        ordered: bool = True,
    ) -> tuple[list[Mapping[str, Any]], str | None]:
        """All rows of ``SELECT * FROM entity [WHERE ...] ORDERBY Id``, deduplicated by Id.

        Returns the rows and the server ``time`` of the first page.

        QuickBooks pages by offset (``STARTPOSITION``), and a filtered set changes while it is
        read: an invoice paid after its page was read leaves ``Balance > '0'``, every later row
        moves one position back, and the row at the next page boundary would never be returned.
        Callers treat a full snapshot as complete (an open item missing from it is closed), so
        a skipped row is not a cosmetic gap. Two measures make the result complete:

        * ``ORDERBY Id`` gives a total order on an immutable key, so a row can only move
          because rows before it entered or left the set;
        * consecutive pages overlap by ``PAGE_OVERLAP`` rows, and a page after the first must
          contain at least one row already read. All rows read so far sort at or before the
          last row read, so finding one of them in a page (a contiguous run of the order) proves
          that the page starts no later than where the previous one ended: nothing in between
          was skipped. A page without such a row (more rows than the overlap left the set
          meanwhile, or the set shrank below the page start) is re-read from further back with
          a doubled overlap (at most half a page); after ``_MAX_REWINDS`` such re-reads the
          call fails retryably rather than return an incomplete set.

        Rows that entered the set before the read position while paging are not returned, and
        rows that left it after being read are returned as they were; both changed after the
        first response's server time, which a later CDC from that time reports.

        ``ordered=False`` is for singletons such as ``Preferences``, which need no paging
        guarantee.
        """
        rows: list[Mapping[str, Any]] = []
        seen: set[str] = set()
        first_time: str | None = None
        overlap = PAGE_OVERLAP if ordered else 0
        start = 1
        rewinds = 0
        for _ in range(_MAX_PAGES):
            # QuickBooks query language, not SQL; entity names and filters are constants of
            # this package, never caller input.
            statement = f"SELECT * FROM {entity}"  # noqa: S608
            if where:
                statement += f" WHERE {where}"
            if ordered:
                statement += " ORDERBY Id"
            statement += f" STARTPOSITION {start} MAXRESULTS {MAX_RESULTS}"
            data = self.get(realm_id, access_token, "query", {"query": statement})
            if first_time is None and isinstance(data.get("time"), str):
                first_time = data["time"]
            response = data.get("QueryResponse")
            page = response.get(entity, []) if isinstance(response, Mapping) else []
            if not isinstance(page, list):
                raise ProviderError(PROVIDER, f"query {entity}: QueryResponse is malformed")
            ids: list[str] = []
            for row in page:
                if not isinstance(row, Mapping) or not isinstance(row.get("Id"), str):
                    raise ProviderError(PROVIDER, f"query {entity}: row without Id")
                ids.append(row["Id"])
            if ordered and start > 1 and seen.isdisjoint(ids):
                rewinds += 1
                if rewinds > _MAX_REWINDS:
                    raise ProviderError(
                        PROVIDER,
                        f"query {entity}: rows kept moving while paging; retry later",
                        retryable=True,
                    )
                # Go back by twice the overlap and keep the larger overlap from here on, so
                # a steady rate of change converges instead of failing on every page.
                overlap = min(2 * overlap, MAX_RESULTS // 2)
                start = max(1, start - overlap)
                continue
            for row, row_id in zip(page, ids, strict=True):
                if row_id not in seen:
                    seen.add(row_id)
                    rows.append(row)
            if len(page) < MAX_RESULTS:
                return rows, first_time
            start += MAX_RESULTS - overlap
        raise ProviderError(PROVIDER, f"query {entity}: more than {_MAX_PAGES} pages")
