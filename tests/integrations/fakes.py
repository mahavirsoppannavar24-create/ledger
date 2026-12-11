"""Test doubles for the Plaid and QuickBooks Online adapter tests.

``FakePlaidApi`` and ``FakeQboApi`` are ``httpx.MockTransport`` handlers. They replay response
shapes from ``testdata/`` (written from the providers' documentation), record every request for
assertions on its shape, and never touch the network.
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import ec

from ledger.config.settings import PlaidSettings, QboSettings, Secret
from ledger.integrations.http import decode_json
from ledger.integrations.qbo.client import dumps_exact

TESTDATA = Path(__file__).parent / "testdata"

PLAID_SECRET = "plaid-test-secret-value"  # test value, not a credential
QBO_CLIENT_SECRET = "qbo-test-client-secret"  # test value, not a credential
QBO_VERIFIER = "qbo-test-verifier-token"  # test value, not a credential
REALM = "9130350000000001"


def read_testdata_bytes(name: str) -> bytes:
    return (TESTDATA / name).read_bytes()


def read_testdata(name: str) -> Any:
    """Test data decoded with Decimal numbers, as the adapters decode provider JSON."""
    return decode_json(read_testdata_bytes(name))


def json_response(
    status: int, payload: Any, headers: Mapping[str, str] | None = None
) -> httpx.Response:
    # Decimal values are written as exact JSON numbers, exactly as the providers send them.
    body = dumps_exact(payload)
    return httpx.Response(
        status, content=body, headers={"content-type": "application/json", **(headers or {})}
    )


def raw_response(
    status: int, content: bytes, headers: Mapping[str, str] | None = None
) -> httpx.Response:
    return httpx.Response(
        status, content=content, headers={"content-type": "application/json", **(headers or {})}
    )


def plaid_settings(**overrides: Any) -> PlaidSettings:
    values: dict[str, Any] = {
        "client_id": "plaid-test-client-id",
        "secret": Secret(PLAID_SECRET),
        "environment": "sandbox",
        "client_name": "Ledger Test",
        "country_codes": ("US", "CA"),
        "language": "en",
        "webhook_url": "https://ledger.example.com/webhooks/plaid",
    }
    values.update(overrides)
    return PlaidSettings(**values)


def qbo_settings(**overrides: Any) -> QboSettings:
    values: dict[str, Any] = {
        "client_id": "qbo-test-client-id",
        "client_secret": Secret(QBO_CLIENT_SECRET),
        "redirect_uri": "https://ledger.example.com/oauth/qbo/callback",
        "environment": "sandbox",
        "minor_version": 75,
        "webhook_verifier_token": Secret(QBO_VERIFIER),
        "writeback_enabled": True,
    }
    values.update(overrides)
    return QboSettings(**values)


# ============================================================================================
# Plaid
# ============================================================================================

Route = Callable[[dict[str, Any], httpx.Request], httpx.Response]


@dataclass
class FakePlaidApi:
    """Routes by path; each route is a list of responders consumed in order (last one repeats)."""

    routes: dict[str, list[Route]] = field(default_factory=dict)
    requests: list[tuple[str, dict[str, Any], httpx.Request]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def on(self, path: str, *responders: Route | httpx.Response | Exception) -> FakePlaidApi:
        def wrap(r: Route | httpx.Response | Exception) -> Route:
            if isinstance(r, httpx.Response):
                return lambda _body, _req: httpx.Response(
                    r.status_code, content=r.content, headers=r.headers
                )
            if isinstance(r, Exception):

                def fail(_body: dict[str, Any], _req: httpx.Request) -> httpx.Response:
                    raise r

                return fail
            return r

        self.routes.setdefault(path, []).extend(wrap(r) for r in responders)
        return self

    def bodies(self, path: str) -> list[dict[str, Any]]:
        return [body for p, body, _ in self.requests if p == path]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.headers["PLAID-CLIENT-ID"] == "plaid-test-client-id"
        assert request.headers["PLAID-SECRET"] == PLAID_SECRET
        assert request.headers["Plaid-Version"] == "2020-09-14"
        body = json.loads(request.content) if request.content else {}
        assert "secret" not in body and "client_id" not in body
        path = request.url.path
        with self.lock:
            self.requests.append((path, body, request))
            queue = self.routes.get(path)
            if not queue:
                raise AssertionError(f"unexpected Plaid request to {path}")
            responder = queue.pop(0) if len(queue) > 1 else queue[0]
        return responder(body, request)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def plaid_error_response(name: str, status: int = 400) -> httpx.Response:
    return raw_response(status, read_testdata_bytes(f"plaid/{name}.json"))


def plaid_error(code: str, error_type: str, status: int = 400) -> httpx.Response:
    return json_response(
        status,
        {
            "error_type": error_type,
            "error_code": code,
            "error_message": f"test error {code}",
            "display_message": None,
            "request_id": f"req-{code.lower()}",
        },
    )


def plaid_transaction(transaction_id: str, amount: Any, **fields: Any) -> dict[str, Any]:
    """A transaction object with the documented fields; ``fields`` override the defaults."""
    txn: dict[str, Any] = {
        "account_id": "BxBXxLj1m4HMXBm9WZZmCWVbPjX16EHwv99vp",
        "amount": amount,
        "iso_currency_code": "USD",
        "unofficial_currency_code": None,
        "authorized_date": None,
        "check_number": None,
        "counterparties": [],
        "date": "2026-02-27",
        "merchant_name": None,
        "name": f"TEST {transaction_id}",
        "original_description": None,
        "payment_meta": {
            "by_order_of": None,
            "payee": None,
            "payer": None,
            "payment_method": None,
            "payment_processor": None,
            "ppd_id": None,
            "reason": None,
            "reference_number": None,
        },
        "pending": False,
        "pending_transaction_id": None,
        "transaction_id": transaction_id,
    }
    txn.update(fields)
    return txn


def sync_page(
    *,
    added: list[dict[str, Any]] | None = None,
    modified: list[dict[str, Any]] | None = None,
    removed: list[dict[str, Any]] | None = None,
    next_cursor: str,
    has_more: bool,
    status: str = "HISTORICAL_UPDATE_COMPLETE",
) -> httpx.Response:
    return json_response(
        200,
        {
            "accounts": [],
            "added": added or [],
            "modified": modified or [],
            "removed": removed or [],
            "next_cursor": next_cursor,
            "has_more": has_more,
            "transactions_update_status": status,
            "request_id": "req-sync",
        },
    )


@dataclass(frozen=True)
class FakePlaidSigningKey:
    """A locally generated P-256 key standing in for one of Plaid's webhook signing keys."""

    kid: str
    private_key: ec.EllipticCurvePrivateKey
    created_at: int = 1_560_000_000
    expired_at: int | None = None

    @staticmethod
    def generate(kid: str, *, expired_at: int | None = None) -> FakePlaidSigningKey:
        return FakePlaidSigningKey(
            kid, ec.generate_private_key(ec.SECP256R1()), expired_at=expired_at
        )

    def jwk(self) -> dict[str, Any]:
        numbers = self.private_key.public_key().public_numbers()

        def b64(value: int) -> str:
            return base64.urlsafe_b64encode(value.to_bytes(32, "big")).rstrip(b"=").decode()

        return {
            "alg": "ES256",
            "created_at": self.created_at,
            "crv": "P-256",
            "expired_at": self.expired_at,
            "kid": self.kid,
            "kty": "EC",
            "use": "sig",
            "x": b64(numbers.x),
            "y": b64(numbers.y),
        }

    def key_response(self) -> httpx.Response:
        return json_response(200, {"key": self.jwk(), "request_id": "req-key"})

    def sign(self, body: bytes, *, iat: datetime | int, body_hash: str | None = None) -> str:
        issued = iat if isinstance(iat, int) else int(iat.timestamp())
        claims = {
            "iat": issued,
            "request_body_sha256": body_hash or hashlib.sha256(body).hexdigest(),
        }
        return jwt.encode(
            claims, self.private_key, algorithm="ES256", headers={"kid": self.kid, "typ": "JWT"}
        )


# ============================================================================================
# QuickBooks Online
# ============================================================================================

QboRoute = Callable[[httpx.Request], httpx.Response]


@dataclass
class FakeQboApi:
    """Routes on (method, path suffix after ``/v3/company/{realm}/``) or on absolute OAuth URLs.

    Query requests are routed as ``("GET", "query:<Entity>")``.
    """

    routes: dict[tuple[str, str], list[QboRoute]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def on(self, method: str, key: str, *responders: QboRoute | httpx.Response) -> FakeQboApi:
        def wrap(r: QboRoute | httpx.Response) -> QboRoute:
            if isinstance(r, httpx.Response):
                return lambda _req: httpx.Response(
                    r.status_code, content=r.content, headers=r.headers
                )
            return r

        self.routes.setdefault((method, key), []).extend(wrap(r) for r in responders)
        return self

    @staticmethod
    def key_of(request: httpx.Request) -> str:
        url = request.url
        if url.host in ("oauth.platform.intuit.com", "developer.api.intuit.com"):
            return str(url.copy_with(query=None))
        prefix = f"/v3/company/{REALM}/"
        assert url.path.startswith(prefix), url.path
        path = url.path[len(prefix) :]
        if path == "query":
            statement = url.params["query"]
            return "query:" + statement.split()[3]
        return path

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.requests.append(request)
            key = (request.method, self.key_of(request))
            queue = self.routes.get(key)
            if not queue:
                raise AssertionError(f"unexpected QuickBooks request {key}")
            responder = queue.pop(0) if len(queue) > 1 else queue[0]
        return responder(request)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def api_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host.endswith("quickbooks.api.intuit.com")]

    def matching(self, method: str, key: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and self.key_of(r) == key]


def query_response(
    entity: str, rows: list[Any], time_text: str = "2026-03-02T04:00:00.000-08:00"
) -> httpx.Response:
    return json_response(
        200,
        {
            "QueryResponse": {entity: rows, "startPosition": 1, "maxResults": len(rows)},
            "time": time_text,
        },
    )


class QueryTable:
    """Answers paged ``SELECT * FROM <entity> ... ORDERBY Id STARTPOSITION s MAXRESULTS m``
    queries from a mutable list of rows the way QuickBooks pages: offset paging over the rows as
    they are *at the time of each request*, ordered by Id. ``rows`` holds the rows matching the
    query's filter; tests change it between pages (``before_page`` runs before each page is
    answered, with the 0-based page number) to model concurrent edits."""

    def __init__(
        self,
        entity: str,
        rows: list[dict[str, Any]],
        before_page: Callable[[int, list[dict[str, Any]]], None] | None = None,
    ) -> None:
        self.entity = entity
        self.rows = rows
        self.before_page = before_page
        self.pages = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        statement = request.url.params["query"]
        words = statement.split()
        assert "ORDERBY" in words and words[words.index("ORDERBY") + 1] == "Id", statement
        start = int(words[words.index("STARTPOSITION") + 1])
        size = int(words[words.index("MAXRESULTS") + 1])
        if self.before_page is not None:
            self.before_page(self.pages, self.rows)
        self.pages += 1
        ordered = sorted(self.rows, key=lambda row: int(row["Id"]))
        return query_response(self.entity, ordered[start - 1 : start - 1 + size])


def form(request: httpx.Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


def basic_credentials(request: httpx.Request) -> tuple[str, str]:
    scheme, _, value = request.headers["Authorization"].partition(" ")
    assert scheme == "Basic"
    user, _, password = base64.b64decode(value).decode().partition(":")
    return user, password


class FakeMonotonic:
    """Deterministic monotonic clock: time moves only when a test sets ``now``."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)


class RecordingSleep:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def no_sleep(_: float) -> None:
    return None
