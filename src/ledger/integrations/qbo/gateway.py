"""``QboGateway`` over the QuickBooks Online Accounting API.

Snapshots
---------
``fetch_full`` pages through open Invoices and Bills (``Balance > '0'`` server-side; Balance is
documented as filterable on both, and the filter is re-applied locally), all Customers and
Vendors (active and inactive: an inactive customer can still have open invoices), bank Accounts,
Terms and Preferences. ``as_of`` is the server time of the *first* response, so a later CDC from
``as_of`` covers every change made while the pages were being read. Queries are paged in ``Id``
order with overlapping, continuity-checked pages (``QboApiClient.query_all``): an invoice paid
while the pages are read cannot shift a still-open one out of the snapshot, which matters
because the caller closes ledger items that a full snapshot does not list.

``fetch_changes`` uses change data capture. CDC looks back at most 30 days and returns at most
1000 objects per response; a response at the cap may be truncated. In that case each entity is
re-read with its own CDC request and, where a single entity still reaches the cap, with paged
queries on ``MetaData.LastUpdatedTime`` (which cannot report deletions; see the integration
notes). Deleted objects (``status == "Deleted"``) are reported in ``deleted``; items whose balance
reached zero in ``closed_item_ids``.

Write-back
----------
``post`` is the only write. Before writing it re-reads every linked Invoice/Bill and compares the
SyncToken, the party, the currency and the open balance with what the proposal was approved
against. The POST carries ``requestid = request.request_id``, so a retry of the same POST (the
client's own retries after a timeout) is deduplicated by QuickBooks. A ``5010`` stale-object
fault is reported as ``stale``.

A difference found by the re-read has two possible causes, and they must not be confused: the
item was changed by someone else (stale: nothing may be written), or an earlier attempt of this
very request was accepted by QuickBooks but its response, or the caller's commit of it, was lost
(a timeout on every attempt, a worker crash before the outcome was stored). The second case
changes the item exactly as this posting would, so reporting it as stale would send a payment
that exists in QuickBooks back for review, and invite a duplicate entered by hand. Every payment
written here therefore carries ``(ledger requestid <request_id>)`` in its ``PrivateNote``. When
the re-read finds a difference, the payments of the same kind dated ``txn_date`` are searched
for that marker; a match is reported as ``posted`` with its Id and nothing is written. Only when
none exists is the result ``stale``. A failure of that search propagates (it is never read as
"not found").
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import httpx

from ledger.config.settings import QboSettings
from ledger.contracts.providers import (
    PostingKind,
    PostingLine,
    PostingRequest,
    PostingResult,
    QboAccount,
    QboEntity,
    QboSnapshot,
    QboTokens,
    QboWebhookEvent,
)
from ledger.contracts.store import Clock
from ledger.domain import Counterparty, OpenItem, PaymentTerms
from ledger.errors import IntegrationUnavailable, MoneyError, ProviderError
from ledger.integrations.http import RetryPolicy
from ledger.integrations.qbo.client import MAX_RESULTS, PROVIDER, QboApiClient
from ledger.integrations.qbo.mapping import (
    CompanyContext,
    UnmappableEntity,
    company_context,
    entity_currency,
    map_account,
    map_counterparty,
    map_item,
    map_term,
    parse_server_time,
    ref_value,
)
from ledger.integrations.qbo.oauth import QboOAuthClient
from ledger.integrations.qbo.throttle import SlidingWindowLimiter
from ledger.integrations.qbo.webhook import parse_events, verify_signature
from ledger.money import Money

log = logging.getLogger(__name__)

CDC_MAX_LOOKBACK: Final = timedelta(days=30)
CDC_MAX_OBJECTS: Final = MAX_RESULTS
CDC_ENTITIES: Final = (
    QboEntity.INVOICE,
    QboEntity.BILL,
    QboEntity.CUSTOMER,
    QboEntity.VENDOR,
    QboEntity.ACCOUNT,
)
MAX_REQUEST_ID: Final = 50
MAX_PRIVATE_NOTE: Final = 4000
STALE_OBJECT: Final = "5010"
OBJECT_NOT_FOUND: Final = "610"


@dataclass(frozen=True, slots=True)
class _PostingShape:
    linked: QboEntity  # the entity the payment lines link to
    read_path: str
    create_path: str
    party_key: str
    result: str  # entity name of the created object (response key and query entity)


_POSTING: Final[Mapping[PostingKind, _PostingShape]] = {
    PostingKind.RECEIVE_PAYMENT: _PostingShape(
        QboEntity.INVOICE, "invoice", "payment", "CustomerRef", "Payment"
    ),
    PostingKind.BILL_PAYMENT: _PostingShape(
        QboEntity.BILL, "bill", "billpayment", "VendorRef", "BillPayment"
    ),
}


def request_marker(request_id: str) -> str:
    """The ``PrivateNote`` suffix that identifies a payment written for ``request_id``. The
    closing parenthesis delimits the id, so one request id never matches a longer one."""
    return f"(ledger requestid {request_id})"


def _private_note(request: PostingRequest) -> str:
    marker = request_marker(request.request_id)
    return f"{request.private_note} {marker}" if request.private_note else marker


@dataclass(slots=True)
class _Changes:
    items: dict[str, OpenItem] = field(default_factory=dict)
    closed: set[str] = field(default_factory=set)
    counterparties: dict[str, Counterparty] = field(default_factory=dict)
    accounts: dict[str, QboAccount] = field(default_factory=dict)
    deleted: set[tuple[QboEntity, str]] = field(default_factory=set)
    skipped: dict[tuple[QboEntity, str], str] = field(default_factory=dict)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sync_token(expected: str) -> str:
    """Accept either a raw SyncToken or the ledger item version ``"st" + SyncToken``."""
    return expected[2:] if expected.startswith("st") else expected


class QboHttpGateway:
    """Implements ``ledger.contracts.providers.QboGateway``. Safe to share between threads."""

    def __init__(
        self,
        settings: QboSettings,
        *,
        clock: Clock,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
        monotonic: Callable[[], float] = time.monotonic,
        retry_policy: RetryPolicy | None = None,
        limiter: SlidingWindowLimiter | None = None,
    ) -> None:
        self._settings = settings
        self._clock = clock
        self._oauth = QboOAuthClient(
            settings, clock=clock, transport=transport, sleep=sleep, jitter=jitter
        )
        self._api = QboApiClient(
            settings,
            limiter=limiter or SlidingWindowLimiter(monotonic=monotonic, sleep=sleep),
            transport=transport,
            sleep=sleep,
            jitter=jitter,
            policy=retry_policy,
        )

    def close(self) -> None:
        self._oauth.close()
        self._api.close()

    # -- OAuth ----------------------------------------------------------------------------------

    def authorization_url(self, *, state: str) -> str:
        return self._oauth.authorization_url(state=state)

    def exchange_code(self, *, code: str, realm_id: str) -> QboTokens:
        return self._oauth.exchange_code(code=code, realm_id=realm_id)

    def refresh(self, *, refresh_token: str) -> QboTokens:
        return self._oauth.refresh(refresh_token=refresh_token)

    def revoke(self, *, token: str) -> None:
        self._oauth.revoke(token=token)

    # -- company context ------------------------------------------------------------------------

    def _preferences(self, realm_id: str, token: str) -> tuple[Mapping[str, Any], str | None]:
        rows, server_time = self._api.query_all(realm_id, token, "Preferences", ordered=False)
        if not rows:
            raise ProviderError(PROVIDER, "Preferences query returned nothing")
        return rows[0], server_time

    def _company(self, realm_id: str, token: str) -> tuple[CompanyContext, datetime]:
        started = self._clock.now()
        preferences, server_time = self._preferences(realm_id, token)
        terms_rows, _ = self._api.query_all(realm_id, token, "Term", "Active IN (true, false)")
        terms: dict[str, PaymentTerms | None] = {}
        for row in terms_rows:
            terms[row["Id"]] = map_term(row)
        as_of = parse_server_time(server_time) or started
        return company_context(realm_id, preferences, terms), as_of

    # -- snapshots ------------------------------------------------------------------------------

    def _absorb(
        self,
        changes: _Changes,
        entity: QboEntity,
        rows: Iterable[Mapping[str, Any]],
        ctx: CompanyContext,
    ) -> None:
        for row in rows:
            eid = row.get("Id")
            if not isinstance(eid, str):
                raise ProviderError(PROVIDER, f"{entity.value} without Id")
            if row.get("status") == "Deleted":
                changes.deleted.add((entity, eid))
                continue
            try:
                if entity in (QboEntity.INVOICE, QboEntity.BILL):
                    mapped = map_item(row, entity, ctx)
                    if isinstance(mapped, str):
                        changes.closed.add(mapped)
                        changes.items.pop(mapped, None)
                    else:
                        changes.items[mapped.item_id] = mapped
                        changes.closed.discard(mapped.item_id)
                    changes.skipped.pop((entity, eid), None)
                elif entity in (QboEntity.CUSTOMER, QboEntity.VENDOR):
                    party = map_counterparty(row, entity, ctx.realm_id)
                    changes.counterparties[party.counterparty_id] = party
                elif entity is QboEntity.ACCOUNT and row.get("AccountType") == "Bank":
                    account = map_account(row)
                    changes.accounts[account.account_id] = account
            except UnmappableEntity as exc:
                # Not representable (e.g. a currency without a known minor unit): left out
                # rather than failing the whole company's sync, and returned in ``skipped`` so
                # the caller raises it for a reviewer.
                log.warning("qbo: %s %s left out: %s", exc.entity, exc.entity_id, exc.reason)
                changes.skipped[(entity, eid)] = exc.reason

    @staticmethod
    def _snapshot(changes: _Changes, as_of: datetime) -> QboSnapshot:
        return QboSnapshot(
            items=tuple(changes.items[k] for k in sorted(changes.items)),
            counterparties=tuple(changes.counterparties[k] for k in sorted(changes.counterparties)),
            accounts=tuple(changes.accounts[k] for k in sorted(changes.accounts)),
            deleted=tuple(sorted(changes.deleted)),
            closed_item_ids=tuple(sorted(changes.closed)),
            as_of=as_of,
            skipped=tuple(
                (entity, eid, reason) for (entity, eid), reason in sorted(changes.skipped.items())
            ),
        )

    def fetch_full(self, *, realm_id: str, access_token: str) -> QboSnapshot:
        ctx, as_of = self._company(realm_id, access_token)
        changes = _Changes()
        plan: Sequence[tuple[QboEntity, str]] = (
            (QboEntity.INVOICE, "Balance > '0'"),
            (QboEntity.BILL, "Balance > '0'"),
            (QboEntity.CUSTOMER, "Active IN (true, false)"),
            (QboEntity.VENDOR, "Active IN (true, false)"),
            (QboEntity.ACCOUNT, "AccountType = 'Bank'"),
        )
        for entity, where in plan:
            rows, _ = self._api.query_all(realm_id, access_token, entity.value, where)
            self._absorb(changes, entity, rows, ctx)
        # A full snapshot lists open items only; nothing is "closed" relative to it.
        changes.closed.clear()
        return self._snapshot(changes, as_of)

    def _cdc(
        self, realm_id: str, token: str, entities: Sequence[QboEntity], since: datetime
    ) -> dict[QboEntity, list[Mapping[str, Any]]]:
        data = self._api.get(
            realm_id,
            token,
            "cdc",
            {"entities": ",".join(e.value for e in entities), "changedSince": _iso(since)},
        )
        out: dict[QboEntity, list[Mapping[str, Any]]] = {e: [] for e in entities}
        responses = data.get("CDCResponse")
        if not isinstance(responses, list):
            raise ProviderError(PROVIDER, "CDC response lacks CDCResponse")
        for response in responses:
            groups = response.get("QueryResponse") if isinstance(response, Mapping) else None
            if not isinstance(groups, list):
                raise ProviderError(PROVIDER, "CDC response lacks QueryResponse")
            for group in groups:
                if not isinstance(group, Mapping):
                    continue
                for entity in entities:
                    rows = group.get(entity.value)
                    if isinstance(rows, list):
                        out[entity].extend(r for r in rows if isinstance(r, Mapping))
        return out

    def fetch_changes(
        self, *, realm_id: str, access_token: str, changed_since: datetime
    ) -> QboSnapshot:
        if changed_since.tzinfo is None:
            raise ValueError("changed_since must be timezone-aware")
        if self._clock.now() - changed_since > CDC_MAX_LOOKBACK:
            raise ProviderError(
                PROVIDER,
                "changed_since is more than 30 days ago; a full fetch is required",
                provider_code="cdc_window_exceeded",
            )
        ctx, as_of = self._company(realm_id, access_token)
        by_entity = self._cdc(realm_id, access_token, CDC_ENTITIES, changed_since)
        if sum(len(rows) for rows in by_entity.values()) >= CDC_MAX_OBJECTS:
            by_entity = {
                entity: self._changes_for(realm_id, access_token, entity, changed_since)
                for entity in CDC_ENTITIES
            }
        changes = _Changes()
        for entity in CDC_ENTITIES:
            self._absorb(changes, entity, by_entity[entity], ctx)
        return self._snapshot(changes, as_of)

    def _changes_for(
        self, realm_id: str, token: str, entity: QboEntity, since: datetime
    ) -> list[Mapping[str, Any]]:
        rows = self._cdc(realm_id, token, (entity,), since)[entity]
        if len(rows) < CDC_MAX_OBJECTS:
            return rows
        log.warning(
            "qbo: CDC for %s reached %d objects; reading changes by query (deletions of this "
            "entity in the window are not visible)",
            entity.value,
            CDC_MAX_OBJECTS,
        )
        queried, _ = self._api.query_all(
            realm_id, token, entity.value, f"MetaData.LastUpdatedTime >= '{_iso(since)}'"
        )
        return queried

    # -- write-back -----------------------------------------------------------------------------

    @staticmethod
    def _validate(request: PostingRequest) -> None:
        if not request.request_id or len(request.request_id) > MAX_REQUEST_ID:
            raise ValueError(f"request_id must be 1..{MAX_REQUEST_ID} characters")
        if not request.lines:
            raise ValueError("a posting needs at least one line")
        if len(_private_note(request)) > MAX_PRIVATE_NOTE:
            raise ValueError(
                f"private_note with the request marker exceeds {MAX_PRIVATE_NOTE} characters"
            )
        currency = request.total.currency
        if request.total.minor <= 0:
            raise ValueError("total must be positive")
        ids = [line.item_external_id for line in request.lines]
        if len(set(ids)) != len(ids):
            raise ValueError("each item may appear in one line only")
        line_sum = 0
        for line in request.lines:
            if line.amount.currency != currency or line.expected_open_balance.currency != currency:
                raise ValueError("all posting amounts must share the total's currency")
            if line.amount.minor <= 0:
                raise ValueError("line amounts must be positive")
            line_sum += line.amount.minor
        if line_sum != request.total.minor:
            raise ValueError("line amounts must sum exactly to the total")

    def post(self, *, realm_id: str, access_token: str, request: PostingRequest) -> PostingResult:
        if not self._settings.writeback_enabled:
            raise IntegrationUnavailable(
                "qbo_writeback", "LEDGER_QBO_WRITEBACK_ENABLED is not 'true'"
            )
        self._validate(request)
        shape = _POSTING[request.kind]
        entity, party_key = shape.linked, shape.party_key
        preferences, _ = self._preferences(realm_id, access_token)
        ctx = company_context(realm_id, preferences, {})
        currency = request.total.currency

        problems: list[str] = []
        for line in request.lines:
            try:
                data = self._api.get(
                    realm_id, access_token, f"{shape.read_path}/{line.item_external_id}"
                )
            except ProviderError as exc:
                if exc.provider_code == OBJECT_NOT_FOUND or exc.status == 404:
                    problems.append(f"{entity.value} {line.item_external_id} no longer exists")
                    continue
                raise
            raw = data.get(entity.value)
            if not isinstance(raw, Mapping):
                raise ProviderError(PROVIDER, f"read {entity.value}: response lacks the object")
            problems.extend(
                self._line_problems(raw, line, request, party_key=party_key, ctx=ctx, entity=entity)
            )
        if problems:
            earlier = self._earlier_posting(realm_id, access_token, request, shape)
            if earlier is not None:
                return earlier
            return PostingResult("stale", None, "; ".join(problems))

        body = self._payload(request, entity, party_key, multi_currency=ctx.multi_currency)
        try:
            created = self._api.request(
                "POST",
                realm_id,
                access_token,
                shape.create_path,
                params={"requestid": request.request_id},
                body=body,
            )
        except ProviderError as exc:
            if exc.provider_code == STALE_OBJECT:
                return PostingResult("stale", None, f"QuickBooks reported a stale object: {exc}")
            raise
        obj = created.get(shape.result)
        external_id = obj.get("Id") if isinstance(obj, Mapping) else None
        if not isinstance(external_id, str) or not external_id:
            raise ProviderError(PROVIDER, f"create {shape.result}: response lacks Id")
        return PostingResult(
            "posted",
            external_id,
            f"created {shape.result} {external_id} for {request.total} ({currency})",
        )

    def _earlier_posting(
        self, realm_id: str, token: str, request: PostingRequest, shape: _PostingShape
    ) -> PostingResult | None:
        """The payment an earlier attempt of ``request`` created, found by its marker.

        Searched by ``TxnDate`` (the date this request writes) rather than through the items'
        ``LinkedTxn`` lists, whose type names for bill payments vary; the marker, not the date,
        is what identifies the payment.
        """
        rows, _ = self._api.query_all(
            realm_id, token, shape.result, f"TxnDate = '{request.txn_date.isoformat()}'"
        )
        marker = request_marker(request.request_id)
        found = [
            row
            for row in rows
            if isinstance(row.get("PrivateNote"), str) and marker in row["PrivateNote"]
        ]
        if not found:
            return None
        found.sort(key=lambda row: (len(row["Id"]), row["Id"]))
        payment = found[0]
        external_id: str = payment["Id"]
        notes = [f"{shape.result} {external_id} was created by an earlier attempt of this request"]
        if len(found) > 1:
            others = ", ".join(row["Id"] for row in found[1:])
            notes.append(f"other {shape.result} objects carry the same request id: {others}")
        differences = self._payment_differences(payment, request, shape)
        if differences:
            notes.append("it was changed in QuickBooks since: " + "; ".join(differences))
        if len(found) > 1 or differences:
            log.warning(
                "qbo: %s %s for request %s differs from the request: %s",
                shape.result,
                external_id,
                request.request_id,
                "; ".join(notes[1:]),
            )
        return PostingResult("posted", external_id, "; ".join(notes))

    @staticmethod
    def _payment_differences(
        payment: Mapping[str, Any], request: PostingRequest, shape: _PostingShape
    ) -> list[str]:
        """How an existing payment differs from what ``request`` would write (party, total,
        linked items and amounts). Empty when it is exactly this request's payment."""
        differences: list[str] = []
        if ref_value(payment, shape.party_key) != request.party_external_id:
            differences.append(f"{shape.party_key} is {ref_value(payment, shape.party_key)!r}")
        currency = request.total.currency
        total = payment.get("TotalAmt")
        if isinstance(total, bool) or not isinstance(total, Decimal | int):
            differences.append("TotalAmt is unreadable")
        elif total != request.total.to_decimal():
            differences.append(f"TotalAmt is {total} {currency}")
        linked: dict[str, Decimal] = {}
        for line in payment.get("Line") or []:
            if not isinstance(line, Mapping):
                continue
            amount = line.get("Amount")
            for link in line.get("LinkedTxn") or []:
                if (
                    isinstance(link, Mapping)
                    and link.get("TxnType") == shape.linked.value
                    and isinstance(link.get("TxnId"), str)
                    and isinstance(amount, Decimal | int)
                    and not isinstance(amount, bool)
                ):
                    linked[link["TxnId"]] = linked.get(link["TxnId"], Decimal(0)) + amount
        expected = {line.item_external_id: line.amount.to_decimal() for line in request.lines}
        if linked != expected:
            differences.append(
                "linked amounts are "
                + ", ".join(f"{k}: {v}" for k, v in sorted(linked.items()))
                + " instead of "
                + ", ".join(f"{k}: {v}" for k, v in sorted(expected.items()))
            )
        return differences

    @staticmethod
    def _line_problems(
        raw: Mapping[str, Any],
        line: PostingLine,
        request: PostingRequest,
        *,
        party_key: str,
        ctx: CompanyContext,
        entity: QboEntity,
    ) -> list[str]:
        label = f"{entity.value} {line.item_external_id}"
        problems: list[str] = []
        token = raw.get("SyncToken")
        expected = _sync_token(line.expected_sync_token)
        if token != expected:
            problems.append(f"{label} SyncToken is {token!r}, approved against {expected!r}")
        if ref_value(raw, party_key) != request.party_external_id:
            problems.append(f"{label} belongs to a different {party_key[:-3].lower()}")
        currency = entity_currency(raw, ctx)
        if currency != request.total.currency:
            problems.append(f"{label} is in {currency}, posting is in {request.total.currency}")
            return problems
        value = raw.get("Balance")
        if isinstance(value, bool) or not isinstance(value, Decimal | int):
            problems.append(f"{label} has an unreadable Balance")
            return problems
        try:
            balance = Money.from_decimal(value, currency)
        except MoneyError as exc:
            problems.append(f"{label} Balance cannot be represented: {exc}")
            return problems
        if balance != line.expected_open_balance:
            problems.append(
                f"{label} open balance is {balance}, approved against {line.expected_open_balance}"
            )
        if line.amount > balance:
            problems.append(f"{label} open balance {balance} is below the amount {line.amount}")
        return problems

    @staticmethod
    def _payload(
        request: PostingRequest, entity: QboEntity, party_key: str, *, multi_currency: bool
    ) -> dict[str, Any]:
        lines = [
            {
                "Amount": line.amount.to_decimal(),
                "LinkedTxn": [{"TxnId": line.item_external_id, "TxnType": entity.value}],
            }
            for line in request.lines
        ]
        body: dict[str, Any] = {
            party_key: {"value": request.party_external_id},
            "TotalAmt": request.total.to_decimal(),
            "TxnDate": request.txn_date.isoformat(),
            "PrivateNote": _private_note(request),
            "Line": lines,
        }
        if request.kind is PostingKind.RECEIVE_PAYMENT:
            body["DepositToAccountRef"] = {"value": request.bank_account_external_id}
        else:
            body["PayType"] = "Check"
            body["CheckPayment"] = {"BankAccountRef": {"value": request.bank_account_external_id}}
        if multi_currency:
            # Required by QuickBooks when multicurrency is enabled for the company.
            body["CurrencyRef"] = {"value": request.total.currency}
        return body

    # -- webhooks -------------------------------------------------------------------------------

    def verify_webhook(
        self, *, body: bytes, signature_header: str | None
    ) -> Sequence[QboWebhookEvent]:
        verifier = self._settings.webhook_verifier_token
        if verifier is None:
            raise IntegrationUnavailable(
                "qbo_webhooks", "LEDGER_QBO_WEBHOOK_VERIFIER_TOKEN is not set"
            )
        verify_signature(body, signature_header, verifier.reveal())
        return tuple(parse_events(body))


def build_qbo_gateway(
    settings: QboSettings,
    *,
    transport: httpx.BaseTransport | None = None,
    clock: Clock,
) -> QboHttpGateway:
    return QboHttpGateway(settings, clock=clock, transport=transport)
