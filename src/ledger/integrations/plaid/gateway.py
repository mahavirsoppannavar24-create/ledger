"""``PlaidGateway`` over the Plaid HTTP API.

``/transactions/sync`` drain semantics
--------------------------------------
* Pages of up to 500 are requested from the caller's cursor until ``has_more`` is false.
* ``TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION`` invalidates every page of the current drain:
  the whole drain restarts from the cursor it began with (Plaid's documented recovery), at most
  ``max_restarts`` times, then fails retryably so the job is re-queued.
* An empty ``next_cursor`` means Plaid has nothing ready (``NOT_READY``): the result is empty and
  carries the caller's cursor unchanged.
* Pages are coalesced per Plaid transaction id in page order (Plaid orders updates by
  modification time): an id added then modified is reported once as added with the final
  content; an id added and removed within the drain is never reported; an id modified then
  removed is reported only as removed. The caller therefore applies ``added``, ``modified`` and
  ``removed`` as disjoint sets.
* Nothing is persisted here; the caller stores the batch and the cursor in one transaction.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

import httpx

from ledger.config.settings import PlaidSettings
from ledger.contracts.providers import (
    BankFeedSync,
    PlaidAccount,
    PlaidItemCredentials,
    PlaidItemStatus,
    PlaidLinkToken,
    PlaidWebhook,
    SkippedTransaction,
)
from ledger.contracts.store import Clock
from ledger.domain import BankTransaction
from ledger.errors import ConfigurationError, ProviderError
from ledger.integrations.http import RetryPolicy, Timeouts
from ledger.integrations.plaid.client import PROVIDER, PlaidClient
from ledger.integrations.plaid.mapping import (
    UnmappableTransaction,
    ledger_txn_id,
    map_account,
    map_transaction,
)
from ledger.integrations.plaid.webhook import PlaidWebhookVerifier

log = logging.getLogger(__name__)

MUTATION_DURING_PAGINATION: Final = "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"
PAGE_SIZE: Final = 500  # Plaid's documented maximum ``count``
MAX_CLIENT_NAME: Final = 30
SKIP_ACCOUNT_NOT_MAPPED: Final = "account_not_mapped"
_CREDENTIAL_ERRORS: Final = frozenset({"INVALID_API_KEYS", "UNAUTHORIZED_ENVIRONMENT"})
# Key lookups run inside an unauthenticated webhook request: one attempt with short timeouts.
# A failure is answered 5xx and Plaid redelivers, which is the retry.
_KEY_LOOKUP_POLICY: Final = RetryPolicy(max_attempts=1)
_KEY_LOOKUP_TIMEOUTS: Final = Timeouts(connect=2.0, read=5.0, write=5.0, pool=1.0)


class _Restart(Exception):
    pass


@dataclass(slots=True)
class _Drain:
    """Accumulated, coalesced state of one drain attempt."""

    changes: dict[str, tuple[str, Mapping[str, Any]]] = field(default_factory=dict)
    removed: dict[str, str] = field(default_factory=dict)  # plaid txn id -> plaid account id
    accounts: dict[str, PlaidAccount] = field(default_factory=dict)
    next_cursor: str = ""
    status: str = ""
    pages: int = 0

    def add(self, raw: Mapping[str, Any]) -> None:
        txn = raw["transaction_id"]
        self.removed.pop(txn, None)
        self.changes[txn] = ("added", raw)

    def modify(self, raw: Mapping[str, Any]) -> None:
        txn = raw["transaction_id"]
        previous = self.changes.get(txn)
        kind = "added" if previous is not None and previous[0] == "added" else "modified"
        self.changes[txn] = (kind, raw)

    def remove(self, txn: str, account_id: str) -> None:
        previous = self.changes.pop(txn, None)
        if previous is not None and previous[0] == "added":
            return  # appeared and vanished within this drain: the caller never saw it
        self.removed[txn] = account_id


def _require_str(data: Mapping[str, Any], key: str, where: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ProviderError(PROVIDER, f"{where}: response lacks {key}")
    return value


def _aware(value: str, where: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ProviderError(PROVIDER, f"{where}: malformed timestamp {value!r}") from None
    if parsed.tzinfo is None:
        raise ProviderError(PROVIDER, f"{where}: timestamp without offset {value!r}")
    return parsed


def _opt_text(raw: Mapping[str, Any], key: str, limit: int = 200) -> str | None:
    value = raw.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()[:limit]
    return None


def _skipped(txn: str, raw: Mapping[str, Any], reason: str) -> SkippedTransaction:
    """What a reviewer needs to act on a rejected record, taken from the raw object as Plaid
    sent it (nothing here is parsed into money: the record failed mapping)."""
    amount = raw.get("amount")
    amount_text = (
        str(amount) if isinstance(amount, Decimal | int) and not isinstance(amount, bool) else None
    )
    return SkippedTransaction(
        plaid_transaction_id=txn,
        plaid_account_id=_opt_text(raw, "account_id"),
        date=_opt_text(raw, "date", 10),
        amount_text=amount_text,
        currency_code=_opt_text(raw, "iso_currency_code", 3)
        or _opt_text(raw, "unofficial_currency_code", 16),
        description=_opt_text(raw, "original_description") or _opt_text(raw, "name"),
        reason=reason,
    )


def _txn_list(page: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    value = page.get(key, [])
    if not isinstance(value, list):
        raise ProviderError(PROVIDER, f"/transactions/sync: {key} is not a list")
    out: list[Mapping[str, Any]] = []
    for entry in value:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("transaction_id"), str):
            raise ProviderError(PROVIDER, f"/transactions/sync: malformed entry in {key}")
        out.append(entry)
    return out


class PlaidHttpGateway:
    """Implements ``ledger.contracts.providers.PlaidGateway``. Safe to share between threads."""

    def __init__(
        self,
        settings: PlaidSettings,
        *,
        clock: Clock,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
        retry_policy: RetryPolicy | None = None,
        max_restarts: int = 3,
    ) -> None:
        if not 1 <= len(settings.client_name) <= MAX_CLIENT_NAME:
            raise ConfigurationError(
                "LEDGER_PLAID_CLIENT_NAME", f"must be 1..{MAX_CLIENT_NAME} characters"
            )
        if not settings.country_codes:
            raise ConfigurationError("LEDGER_PLAID_COUNTRY_CODES", "at least one country code")
        self._settings = settings
        self._clock = clock
        self._max_restarts = max_restarts
        self._client = PlaidClient(
            settings, transport=transport, sleep=sleep, jitter=jitter, policy=retry_policy
        )
        self._verifier = PlaidWebhookVerifier(self._fetch_verification_key, clock)

    def close(self) -> None:
        self._client.close()

    # -- Link -----------------------------------------------------------------------------------

    def create_link_token(
        self, *, client_user_id: str, access_token: str | None = None
    ) -> PlaidLinkToken:
        if not client_user_id:
            raise ValueError("client_user_id must be a non-empty opaque identifier")
        body: dict[str, Any] = {
            "client_name": self._settings.client_name,
            "language": self._settings.language,
            "country_codes": list(self._settings.country_codes),
            "user": {"client_user_id": client_user_id},
        }
        if access_token is None:
            body["products"] = ["transactions"]
            # Only honoured when the Item is created; Plaid ignores it for an existing Item.
            body["transactions"] = {"days_requested": self._settings.days_requested}
        else:
            # Update mode: the existing Item, no products (Plaid: products "should be omitted"
            # in update mode unless adding a credit product). The webhook is sent again so the
            # Item keeps reporting to this deployment.
            if not access_token:
                raise ValueError("access_token for update mode is empty")
            body["access_token"] = access_token
        if self._settings.webhook_url:
            body["webhook"] = self._settings.webhook_url
        data = self._client.post("/link/token/create", body, repeatable=True)
        where = "/link/token/create"
        return PlaidLinkToken(
            link_token=_require_str(data, "link_token", where),
            expiration=_aware(_require_str(data, "expiration", where), where),
            request_id=_require_str(data, "request_id", where),
        )

    def exchange_public_token(self, public_token: str) -> PlaidItemCredentials:
        if not public_token:
            raise ValueError("public_token is empty")
        where = "/item/public_token/exchange"
        data = self._client.post(where, {"public_token": public_token}, repeatable=False)
        return PlaidItemCredentials(
            item_id=_require_str(data, "item_id", where),
            access_token=_require_str(data, "access_token", where),
            request_id=_require_str(data, "request_id", where),
        )

    def remove_item(self, *, access_token: str) -> None:
        self._client.post("/item/remove", {"access_token": access_token}, repeatable=True)

    def item_status(self, *, access_token: str) -> PlaidItemStatus:
        where = "/item/get"
        data = self._client.post(where, {"access_token": access_token}, repeatable=True)
        item = data.get("item")
        if not isinstance(item, Mapping):
            raise ProviderError(PROVIDER, "/item/get: response lacks item")
        error = item.get("error")
        error_code = None
        if isinstance(error, Mapping):
            code = error.get("error_code")
            error_code = code if isinstance(code, str) and code else "UNKNOWN_ITEM_ERROR"
        expires = item.get("consent_expiration_time")
        return PlaidItemStatus(
            item_id=_require_str(item, "item_id", where),
            error_code=error_code,
            consent_expiration_time=_aware(expires, where) if isinstance(expires, str) else None,
        )

    # -- transactions/sync ----------------------------------------------------------------------

    def _item_id(self, access_token: str) -> str:
        return self.item_status(access_token=access_token).item_id

    def _page(self, access_token: str, cursor: str | None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "access_token": access_token,
            "count": PAGE_SIZE,
            "options": {"include_original_description": True},
        }
        if cursor:
            body["cursor"] = cursor
        try:
            return self._client.post("/transactions/sync", body, repeatable=True)
        except ProviderError as exc:
            if exc.provider_code == MUTATION_DURING_PAGINATION:
                raise _Restart from None
            raise

    def _drain(self, access_token: str, start: str | None) -> _Drain:
        drain = _Drain()
        cursor = start
        while True:
            page = self._page(access_token, cursor)
            drain.pages += 1
            status = page.get("transactions_update_status")
            drain.status = status if isinstance(status, str) else ""
            for raw_account in page.get("accounts") or []:
                if isinstance(raw_account, Mapping):
                    account = map_account(raw_account)
                    if account is not None:
                        drain.accounts[account.account_id] = account
            next_cursor = page.get("next_cursor")
            if not isinstance(next_cursor, str):
                raise ProviderError(PROVIDER, "/transactions/sync: response lacks next_cursor")
            if next_cursor == "":
                # No data ready yet (e.g. NOT_READY right after Link): report nothing and keep
                # the caller's cursor, so no partially drained page can be stored.
                return _Drain(
                    accounts=drain.accounts,
                    next_cursor=start or "",
                    status=drain.status,
                    pages=drain.pages,
                )
            for raw in _txn_list(page, "added"):
                drain.add(raw)
            for raw in _txn_list(page, "modified"):
                drain.modify(raw)
            for raw in _txn_list(page, "removed"):
                account_id = raw.get("account_id")
                drain.remove(
                    raw["transaction_id"], account_id if isinstance(account_id, str) else ""
                )
            drain.next_cursor = next_cursor
            if page.get("has_more") is not True:
                return drain
            if next_cursor == cursor:
                raise ProviderError(
                    PROVIDER,
                    "/transactions/sync: has_more with an unchanged cursor",
                    retryable=True,
                )
            cursor = next_cursor

    def sync_transactions(
        self,
        *,
        access_token: str,
        cursor: str | None,
        ledger_account_ids: Mapping[str, str],
        item_id: str | None = None,
    ) -> BankFeedSync:
        # /transactions/sync does not return the item id that scopes SourceRefs; the caller
        # usually knows it from the token exchange, otherwise one /item/get call supplies it.
        if item_id is None:
            item_id = self._item_id(access_token)
        start = cursor or None
        restarts = 0
        while True:
            try:
                drain = self._drain(access_token, start)
                break
            except _Restart:
                restarts += 1
                log.info("plaid sync restarted after mutation during pagination (%d)", restarts)
                if restarts > self._max_restarts:
                    raise ProviderError(
                        PROVIDER,
                        f"transactions changed during pagination {restarts} times; retry later",
                        provider_code=MUTATION_DURING_PAGINATION,
                        retryable=True,
                    ) from None
        return self._result(drain, item_id, ledger_account_ids, restarts)

    def _result(
        self,
        drain: _Drain,
        item_id: str,
        ledger_account_ids: Mapping[str, str],
        restarts: int,
    ) -> BankFeedSync:
        added: list[BankTransaction] = []
        modified: list[BankTransaction] = []
        skipped: list[SkippedTransaction] = []
        for txn, (kind, raw) in drain.changes.items():
            plaid_account = raw.get("account_id")
            ledger_account = (
                ledger_account_ids.get(plaid_account) if isinstance(plaid_account, str) else None
            )
            if ledger_account is None:
                skipped.append(_skipped(txn, raw, SKIP_ACCOUNT_NOT_MAPPED))
                continue
            try:
                mapped = map_transaction(raw, item_id=item_id, ledger_account_id=ledger_account)
            except UnmappableTransaction as exc:
                skipped.append(_skipped(exc.transaction_id, raw, exc.reason))
                continue
            (added if kind == "added" else modified).append(mapped)
        removed: list[str] = []
        for txn, plaid_account in drain.removed.items():
            ledger_account = ledger_account_ids.get(plaid_account)
            if ledger_account is None:
                skipped.append(
                    _skipped(txn, {"account_id": plaid_account}, SKIP_ACCOUNT_NOT_MAPPED)
                )
                continue
            removed.append(ledger_txn_id(ledger_account, txn))
        if skipped:
            log.warning(
                "plaid sync skipped %d transaction(s): %s",
                len(skipped),
                sorted({s.reason for s in skipped}),
            )
        return BankFeedSync(
            added=tuple(added),
            modified=tuple(modified),
            removed=tuple(removed),
            accounts=tuple(drain.accounts[k] for k in sorted(drain.accounts)),
            next_cursor=drain.next_cursor,
            update_status=drain.status,
            pages=drain.pages,
            restarts=restarts,
            skipped=tuple(skipped),
        )

    # -- webhooks -------------------------------------------------------------------------------

    def _fetch_verification_key(self, kid: str) -> Mapping[str, Any] | None:
        try:
            data = self._client.post(
                "/webhook_verification_key/get",
                {"key_id": kid},
                repeatable=True,
                policy=_KEY_LOOKUP_POLICY,
                timeouts=_KEY_LOOKUP_TIMEOUTS,
            )
        except ProviderError as exc:
            # Plaid answers an unknown key id with a 400-class input error. Rejected API keys
            # are a configuration problem, not a verdict about the webhook.
            if (
                not exc.retryable
                and exc.status in (400, 404)
                and exc.provider_code not in _CREDENTIAL_ERRORS
            ):
                return None
            raise
        key = data.get("key")
        return key if isinstance(key, Mapping) else None

    def verify_webhook(self, *, body: bytes, verification_header: str | None) -> PlaidWebhook:
        return self._verifier.verify(body=body, verification_header=verification_header)


def build_plaid_gateway(
    settings: PlaidSettings,
    *,
    transport: httpx.BaseTransport | None = None,
    clock: Clock,
) -> PlaidHttpGateway:
    return PlaidHttpGateway(settings, clock=clock, transport=transport)
