"""Bank accounts, transactions, open items, counterparties and aliases.

Transactions and items keep a *current* row plus insert-only version rows. ``version`` is the
caller's content hash: an identical version is a no-op, a different one appends a version row
(``version_no`` + 1, ``observed_at`` = now) and replaces the current row. ``observed_at`` is when a
version was first seen: the effective-open-balance rule (``ledger.item_unreflected_minor``) only
counts versions observed after a posting mark as evidence that the source shows the posting, so
it is never moved by re-importing an identical version.
"""

from __future__ import annotations

from collections import Counter as CounterOf
from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from typing import Any, Final

from ledger.canonical import content_id, digest, to_canonical
from ledger.codec import decode
from ledger.contracts.store import BankAccountRecord, EventType, UpsertSummary
from ledger.domain import Alias, BankTransaction, Counterparty, OpenItem, SourceSystem, TxnStatus
from ledger.errors import ConflictError, InputError, NotFound
from ledger.money import Money
from ledger.store.repositories._base import Row, StoreContext, jsonb, try_uuid

MAX_LIST_LIMIT: Final = 5000


def _account(row: Row) -> BankAccountRecord:
    return BankAccountRecord(
        account_id=row["account_id"],
        workspace_id=str(row["workspace_id"]),
        display_name=row["display_name"],
        currency=row["currency"],
        source_system=SourceSystem(row["source_system"]),
        external_id=row["external_id"],
        connection_id=None if row["connection_id"] is None else str(row["connection_id"]),
    )


def decode_txn(record: Any) -> BankTransaction:
    return decode(BankTransaction, record)


def decode_item(record: Any, effective_open_minor: int | None = None) -> OpenItem:
    item = decode(OpenItem, record)
    if effective_open_minor is None:
        return item
    return replace(item, open_amount=Money(int(effective_open_minor), item.open_amount.currency))


def removed_version(previous: str) -> str:
    """Version of a transaction after its source removed it (distinct from every content hash
    the source could send, so a later re-add is recognised as a change)."""
    return "removed-" + digest(["removed", previous])[:24]


def closed_version(previous: str) -> str:
    """Version of an item after its source reported it settled or deleted without a new
    version token."""
    return "closed-" + digest(["closed", previous])[:24]


def _unique_ids(ids: Sequence[str], what: str) -> None:
    dupes = sorted(k for k, n in CounterOf(ids).items() if n > 1)
    if dupes:
        raise InputError(f"duplicate {what} ids in one batch: {dupes[:5]}")


class PostgresSourceRepository:
    def __init__(self, ctx: StoreContext) -> None:
        self._ctx = ctx

    # -- bank accounts ------------------------------------------------------------------------

    def ensure_bank_account(
        self,
        *,
        display_name: str,
        currency: str,
        source_system: SourceSystem,
        external_id: str | None,
        connection_id: str | None = None,
    ) -> BankAccountRecord:
        ctx = self._ctx
        ctx.lock_workspace()
        if len(currency) != 3 or not currency.isupper():
            raise InputError(f"currency must be an ISO 4217 code, got {currency!r}")
        conn_uuid = None
        if connection_id is not None:
            conn_uuid = try_uuid(connection_id)
            found = conn_uuid and ctx.row(
                "SELECT 1 FROM ledger.connections WHERE connection_id = %(c)s AND "
                "workspace_id = %(ws)s",
                {"c": conn_uuid, "ws": ctx.ws},
            )
            if not found:
                raise NotFound(f"connection {connection_id!r} not found")
        identity = external_id if external_id is not None else f"name:{display_name}"
        account_id = content_id("acct", ctx.ws_text, source_system.value, identity)
        now = ctx.now()
        inserted = ctx.row(
            """INSERT INTO ledger.bank_accounts (account_id, workspace_id, display_name, currency,
                   source_system, external_id, connection_id, created_at)
               VALUES (%(id)s, %(ws)s, %(name)s, %(cur)s, %(sys)s, %(ext)s, %(conn)s, %(now)s)
               ON CONFLICT (account_id) DO NOTHING
               RETURNING *""",
            {
                "id": account_id,
                "ws": ctx.ws,
                "name": display_name,
                "cur": currency,
                "sys": source_system.value,
                "ext": external_id,
                "conn": conn_uuid,
                "now": now,
            },
        )
        if inserted is not None:
            record = _account(inserted)
            # The external id may be an account number digest; it stays out of the audit payload.
            ctx.emit(
                EventType.BANK_ACCOUNT_REGISTERED,
                {
                    "account_id": account_id,
                    "display_name": display_name,
                    "currency": currency,
                    "source_system": source_system.value,
                    "connection_id": connection_id,
                },
                (account_id,),
            )
            return record
        existing = ctx.row(
            "SELECT * FROM ledger.bank_accounts WHERE account_id = %(id)s FOR UPDATE",
            {"id": account_id},
        )
        if existing is None or existing["workspace_id"] != ctx.ws:
            raise ConflictError(f"bank account id {account_id} belongs to another workspace")
        if existing["currency"] != currency:
            raise ConflictError(
                f"bank account {account_id} exists with currency {existing['currency']}, "
                f"not {currency}"
            )
        if conn_uuid is not None and existing["connection_id"] != conn_uuid:
            if existing["connection_id"] is not None:
                raise ConflictError(
                    f"bank account {account_id} is bound to connection {existing['connection_id']}"
                )
            existing = ctx.row(
                "UPDATE ledger.bank_accounts SET connection_id = %(c)s WHERE account_id = %(id)s "
                "RETURNING *",
                {"c": conn_uuid, "id": account_id},
            )
            assert existing is not None
            ctx.emit(
                EventType.BANK_ACCOUNT_CONNECTED,
                {
                    "account_id": account_id,
                    "connection_id": connection_id,
                },
                (account_id,),
            )
        return _account(existing)

    def list_bank_accounts(self) -> Sequence[BankAccountRecord]:
        rows = self._ctx.rows(
            "SELECT * FROM ledger.bank_accounts WHERE workspace_id = %(ws)s ORDER BY account_id",
            {"ws": self._ctx.ws},
        )
        return [_account(r) for r in rows]

    # -- transactions -------------------------------------------------------------------------

    def upsert_transactions(self, txns: Sequence[BankTransaction]) -> UpsertSummary:
        ctx = self._ctx
        if not txns:
            return UpsertSummary()
        ctx.lock_workspace()
        _unique_ids([t.txn_id for t in txns], "transaction")
        accounts = {
            r["account_id"]: r["currency"]
            for r in ctx.rows(
                "SELECT account_id, currency FROM ledger.bank_accounts "
                "WHERE workspace_id = %(ws)s AND account_id = ANY(%(ids)s)",
                {"ws": ctx.ws, "ids": sorted({t.account_id for t in txns})},
            )
        }
        for t in txns:
            if t.account_id not in accounts:
                raise NotFound(f"bank account {t.account_id!r} not found in this workspace")
            if t.amount.currency != accounts[t.account_id]:
                raise InputError(
                    f"transaction {t.txn_id} is in {t.amount.currency} but account "
                    f"{t.account_id} is in {accounts[t.account_id]}"
                )
        ordered = sorted(txns, key=lambda t: t.txn_id)
        existing = {
            r["txn_id"]: r
            for r in ctx.rows(
                """SELECT t.txn_id, t.workspace_id, t.account_id, t.source_system, t.external_id,
                          t.current_version,
                          (SELECT max(v.version_no) FROM ledger.bank_transaction_versions v
                            WHERE v.txn_id = t.txn_id) AS last_version_no
                     FROM ledger.bank_transactions t
                    WHERE t.txn_id = ANY(%(ids)s)
                    ORDER BY t.txn_id
                      FOR UPDATE OF t""",
                {"ids": [t.txn_id for t in ordered]},
            )
        }
        now = ctx.now()
        created: list[BankTransaction] = []
        updated: list[tuple[BankTransaction, int]] = []
        unchanged = 0
        for t in ordered:
            row = existing.get(t.txn_id)
            if row is None:
                created.append(t)
                continue
            if row["workspace_id"] != ctx.ws:
                raise ConflictError(f"transaction id {t.txn_id} belongs to another workspace")
            identity = (t.account_id, t.source.system.value, t.source.external_id)
            if identity != (row["account_id"], row["source_system"], row["external_id"]):
                raise ConflictError(
                    f"transaction {t.txn_id} changed its source identity; ids must be derived "
                    "from (account, source system, external id)"
                )
            if row["current_version"] == t.version:
                unchanged += 1
            else:
                updated.append((t, int(row["last_version_no"] or 0) + 1))
        ctx.executemany(
            """INSERT INTO ledger.bank_transactions (txn_id, workspace_id, account_id,
                   source_system, external_id, status, booked_date, amount_minor, currency,
                   current_version, record, first_seen_at, updated_at)
               VALUES (%(id)s, %(ws)s, %(acct)s, %(sys)s, %(ext)s, %(status)s, %(booked)s,
                   %(amount)s, %(cur)s, %(version)s, %(record)s, %(now)s, %(now)s)""",
            [self._txn_params(t, now) for t in created],
        )
        ctx.executemany(
            """UPDATE ledger.bank_transactions
                  SET status = %(status)s, booked_date = %(booked)s, amount_minor = %(amount)s,
                      currency = %(cur)s, current_version = %(version)s, record = %(record)s,
                      updated_at = %(now)s
                WHERE txn_id = %(id)s""",
            [self._txn_params(t, now) for t, _ in updated],
        )
        versions = [(t, 1) for t in created] + updated
        ctx.executemany(
            """INSERT INTO ledger.bank_transaction_versions (txn_id, version_no, version, record,
                   observed_at)
               VALUES (%(id)s, %(no)s, %(version)s, %(record)s, %(now)s)""",
            [
                {"id": t.txn_id, "no": no, "version": t.version, "record": jsonb(t), "now": now}
                for t, no in versions
            ],
        )
        summary = UpsertSummary(created=len(created), updated=len(updated), unchanged=unchanged)
        if created or updated:
            system_file = all(t.source.system is SourceSystem.FILE for t in txns)
            ctx.emit(
                EventType.STATEMENT_IMPORTED if system_file else EventType.SOURCE_SYNCED,
                {
                    "change": "transactions_upserted",
                    "accounts": sorted({t.account_id for t in txns}),
                    "created": summary.created,
                    "updated": summary.updated,
                    "unchanged": summary.unchanged,
                },
                [t.txn_id for t in created] + [t.txn_id for t, _ in updated],
            )
        return summary

    def _txn_params(self, t: BankTransaction, now: Any) -> dict[str, Any]:
        return {
            "id": t.txn_id,
            "ws": self._ctx.ws,
            "acct": t.account_id,
            "sys": t.source.system.value,
            "ext": t.source.external_id,
            "status": t.status.value,
            "booked": t.booked_date,
            "amount": t.amount.minor,
            "cur": t.amount.currency,
            "version": t.version,
            "record": jsonb(t),
            "now": now,
        }

    def mark_transactions_removed(self, txn_ids: Sequence[str]) -> UpsertSummary:
        """Ids the store has never seen are ignored (a provider may remove a pending
        transaction before it was ever synced); already removed ones count as unchanged."""
        ctx = self._ctx
        if not txn_ids:
            return UpsertSummary()
        ctx.lock_workspace()
        rows = ctx.rows(
            """SELECT t.txn_id, t.status, t.current_version, t.record,
                      (SELECT max(v.version_no) FROM ledger.bank_transaction_versions v
                        WHERE v.txn_id = t.txn_id) AS last_version_no
                 FROM ledger.bank_transactions t
                WHERE t.workspace_id = %(ws)s AND t.txn_id = ANY(%(ids)s)
                ORDER BY t.txn_id
                  FOR UPDATE OF t""",
            {"ws": ctx.ws, "ids": sorted(set(txn_ids))},
        )
        now = ctx.now()
        removed: list[str] = []
        unchanged = 0
        for row in rows:
            if row["status"] == TxnStatus.REMOVED.value:
                unchanged += 1
                continue
            txn = decode_txn(row["record"])
            new = replace(
                txn, status=TxnStatus.REMOVED, version=removed_version(row["current_version"])
            )
            ctx.execute(
                """UPDATE ledger.bank_transactions
                      SET status = 'removed', current_version = %(version)s, record = %(record)s,
                          updated_at = %(now)s
                    WHERE txn_id = %(id)s""",
                {"version": new.version, "record": jsonb(new), "now": now, "id": new.txn_id},
            )
            ctx.execute(
                """INSERT INTO ledger.bank_transaction_versions (txn_id, version_no, version,
                       record, observed_at)
                   VALUES (%(id)s, %(no)s, %(version)s, %(record)s, %(now)s)""",
                {
                    "id": new.txn_id,
                    "no": int(row["last_version_no"] or 0) + 1,
                    "version": new.version,
                    "record": jsonb(new),
                    "now": now,
                },
            )
            removed.append(new.txn_id)
        if removed:
            ctx.emit(
                EventType.SOURCE_SYNCED,
                {"change": "transactions_removed", "removed": len(removed)},
                removed,
            )
        return UpsertSummary(removed=len(removed), unchanged=unchanged)

    # -- items --------------------------------------------------------------------------------

    def upsert_items(self, items: Sequence[OpenItem]) -> UpsertSummary:
        ctx = self._ctx
        if not items:
            return UpsertSummary()
        ctx.lock_workspace()
        _unique_ids([i.item_id for i in items], "item")
        for i in items:
            if i.total.minor <= 0 or i.open_amount.minor < 0:
                raise InputError(f"item {i.item_id}: total must be > 0 and open amount >= 0")
            if i.open_amount.currency != i.total.currency:
                raise InputError(f"item {i.item_id}: open amount and total currencies differ")
            if i.open_amount.minor > i.total.minor:
                raise InputError(f"item {i.item_id}: open amount exceeds total")
        known = {
            r["counterparty_id"]
            for r in ctx.rows(
                "SELECT counterparty_id FROM ledger.counterparties "
                "WHERE workspace_id = %(ws)s AND counterparty_id = ANY(%(ids)s)",
                {"ws": ctx.ws, "ids": sorted({i.counterparty_id for i in items})},
            )
        }
        for i in items:
            if i.counterparty_id not in known:
                raise NotFound(f"counterparty {i.counterparty_id!r} not found in this workspace")
        ordered = sorted(items, key=lambda i: i.item_id)
        existing = {
            r["item_id"]: r
            for r in ctx.rows(
                """SELECT o.item_id, o.workspace_id, o.source_system, o.source_scope,
                          o.external_type, o.external_id, o.current_version,
                          (SELECT max(v.version_no) FROM ledger.open_item_versions v
                            WHERE v.item_id = o.item_id) AS last_version_no
                     FROM ledger.open_items o
                    WHERE o.item_id = ANY(%(ids)s)
                    ORDER BY o.item_id
                      FOR UPDATE OF o""",
                {"ids": [i.item_id for i in ordered]},
            )
        }
        now = ctx.now()
        created: list[OpenItem] = []
        updated: list[tuple[OpenItem, int]] = []
        unchanged = 0
        for i in ordered:
            row = existing.get(i.item_id)
            if row is None:
                created.append(i)
                continue
            if row["workspace_id"] != ctx.ws:
                raise ConflictError(f"item id {i.item_id} belongs to another workspace")
            identity = (
                i.source.system.value,
                i.source.scope,
                i.source.external_type,
                i.source.external_id,
            )
            stored = (
                row["source_system"],
                row["source_scope"],
                row["external_type"],
                row["external_id"],
            )
            if identity != stored:
                raise ConflictError(f"item {i.item_id} changed its source identity")
            if row["current_version"] == i.version:
                unchanged += 1
            else:
                updated.append((i, int(row["last_version_no"] or 0) + 1))
        ctx.executemany(
            """INSERT INTO ledger.open_items (item_id, workspace_id, source_system, source_scope,
                   external_type, external_id, kind, direction, counterparty_id, currency,
                   total_minor, source_open_minor, status, current_version, record, observed_at,
                   updated_at)
               VALUES (%(id)s, %(ws)s, %(sys)s, %(scope)s, %(etype)s, %(ext)s, %(kind)s,
                   %(direction)s, %(cp)s, %(cur)s, %(total)s, %(open)s, %(status)s, %(version)s,
                   %(record)s, %(now)s, %(now)s)""",
            [self._item_params(i, now) for i in created],
        )
        ctx.executemany(
            """UPDATE ledger.open_items
                  SET kind = %(kind)s, direction = %(direction)s, counterparty_id = %(cp)s,
                      currency = %(cur)s, total_minor = %(total)s, source_open_minor = %(open)s,
                      status = %(status)s, current_version = %(version)s, record = %(record)s,
                      observed_at = %(now)s, updated_at = %(now)s
                WHERE item_id = %(id)s""",
            [self._item_params(i, now) for i, _ in updated],
        )
        versions = [(i, 1) for i in created] + updated
        ctx.executemany(
            """INSERT INTO ledger.open_item_versions (item_id, version_no, version,
                   source_open_minor, record, observed_at)
               VALUES (%(id)s, %(no)s, %(version)s, %(open)s, %(record)s, %(now)s)""",
            [
                {
                    "id": i.item_id,
                    "no": no,
                    "version": i.version,
                    "open": i.open_amount.minor,
                    "record": jsonb(i),
                    "now": now,
                }
                for i, no in versions
            ],
        )
        summary = UpsertSummary(created=len(created), updated=len(updated), unchanged=unchanged)
        if created or updated:
            system_file = all(i.source.system is SourceSystem.FILE for i in items)
            ctx.emit(
                EventType.ITEMS_IMPORTED if system_file else EventType.SOURCE_SYNCED,
                {
                    "change": "items_upserted",
                    "created": summary.created,
                    "updated": summary.updated,
                    "unchanged": summary.unchanged,
                },
                [i.item_id for i in created] + [i.item_id for i, _ in updated],
            )
        return summary

    def _item_params(self, i: OpenItem, now: Any) -> dict[str, Any]:
        return {
            "id": i.item_id,
            "ws": self._ctx.ws,
            "sys": i.source.system.value,
            "scope": i.source.scope,
            "etype": i.source.external_type,
            "ext": i.source.external_id,
            "kind": i.kind.value,
            "direction": i.direction.value,
            "cp": i.counterparty_id,
            "cur": i.total.currency,
            "total": i.total.minor,
            "open": i.open_amount.minor,
            "status": "open" if i.open_amount.minor > 0 else "closed",
            "version": i.version,
            "record": jsonb(i),
            "now": now,
        }

    # -- counterparties and aliases ----------------------------------------------------------

    def upsert_counterparties(self, counterparties: Sequence[Counterparty]) -> UpsertSummary:
        ctx = self._ctx
        if not counterparties:
            return UpsertSummary()
        ctx.lock_workspace()
        _unique_ids([c.counterparty_id for c in counterparties], "counterparty")
        ordered = sorted(counterparties, key=lambda c: c.counterparty_id)
        existing = {
            r["counterparty_id"]: r
            for r in ctx.rows(
                """SELECT counterparty_id, workspace_id, record FROM ledger.counterparties
                    WHERE counterparty_id = ANY(%(ids)s) ORDER BY counterparty_id FOR UPDATE""",
                {"ids": [c.counterparty_id for c in ordered]},
            )
        }
        now = ctx.now()
        created: list[Counterparty] = []
        updated: list[Counterparty] = []
        unchanged = 0
        for c in ordered:
            row = existing.get(c.counterparty_id)
            if row is None:
                created.append(c)
            elif row["workspace_id"] != ctx.ws:
                raise ConflictError(
                    f"counterparty id {c.counterparty_id} belongs to another workspace"
                )
            elif row["record"] == to_canonical(c):
                unchanged += 1
            else:
                updated.append(c)

        def params(c: Counterparty) -> dict[str, Any]:
            return {
                "id": c.counterparty_id,
                "ws": ctx.ws,
                "name": c.display_name,
                "role": c.role.value,
                "tax": c.tax_id_digest,
                "record": jsonb(c),
                "now": now,
            }

        ctx.executemany(
            """INSERT INTO ledger.counterparties (counterparty_id, workspace_id, display_name, role,
                   tax_id_digest, record, updated_at)
               VALUES (%(id)s, %(ws)s, %(name)s, %(role)s, %(tax)s, %(record)s, %(now)s)""",
            [params(c) for c in created],
        )
        ctx.executemany(
            """UPDATE ledger.counterparties
                  SET display_name = %(name)s, role = %(role)s, tax_id_digest = %(tax)s,
                      record = %(record)s, updated_at = %(now)s
                WHERE counterparty_id = %(id)s""",
            [params(c) for c in updated],
        )
        summary = UpsertSummary(created=len(created), updated=len(updated), unchanged=unchanged)
        if created or updated:
            ctx.emit(
                EventType.COUNTERPARTY_UPSERTED,
                {"created": summary.created, "updated": summary.updated},
                [c.counterparty_id for c in created + updated],
            )
        return summary

    def add_aliases(self, aliases: Sequence[Alias]) -> int:
        ctx = self._ctx
        if not aliases:
            return 0
        ctx.lock_workspace()
        known = {
            r["counterparty_id"]
            for r in ctx.rows(
                "SELECT counterparty_id FROM ledger.counterparties "
                "WHERE workspace_id = %(ws)s AND counterparty_id = ANY(%(ids)s)",
                {"ws": ctx.ws, "ids": sorted({a.counterparty_id for a in aliases})},
            )
        }
        for a in aliases:
            if a.counterparty_id not in known:
                raise NotFound(f"counterparty {a.counterparty_id!r} not found in this workspace")
            if not 1 <= len(a.text) <= 500:
                raise InputError("alias text must be 1..500 characters")
        unique = sorted(
            {(a.counterparty_id, a.text, a.source.value): a for a in aliases}.values(),
            key=lambda a: (a.counterparty_id, a.text, a.source.value),
        )
        inserted = ctx.rows(
            """INSERT INTO ledger.aliases (workspace_id, counterparty_id, text, source, provenance,
                   created_by, created_at)
               SELECT %(ws)s, a.cp, a.text, a.source, a.prov, %(actor)s, %(now)s
                 FROM unnest(%(cps)s::text[], %(texts)s::text[], %(sources)s::text[],
                             %(provs)s::text[]) AS a(cp, text, source, prov)
               ON CONFLICT (counterparty_id, text, source) DO NOTHING
               RETURNING counterparty_id, text, source""",
            {
                "ws": ctx.ws,
                "actor": ctx.actor.subject,
                "now": ctx.now(),
                "cps": [a.counterparty_id for a in unique],
                "texts": [a.text for a in unique],
                "sources": [a.source.value for a in unique],
                "provs": [a.provenance for a in unique],
            },
        )
        if inserted:
            ctx.emit(
                EventType.ALIAS_ADDED,
                {
                    "aliases": [
                        {
                            "counterparty_id": r["counterparty_id"],
                            "text": r["text"],
                            "source": r["source"],
                        }
                        for r in inserted
                    ]
                },
                sorted({r["counterparty_id"] for r in inserted}),
            )
        return len(inserted)

    # -- reads --------------------------------------------------------------------------------

    def get_transaction(self, txn_id: str) -> BankTransaction | None:
        row = self._ctx.row(
            "SELECT record FROM ledger.bank_transactions WHERE workspace_id = %(ws)s "
            "AND txn_id = %(id)s",
            {"ws": self._ctx.ws, "id": txn_id},
        )
        return None if row is None else decode_txn(row["record"])

    def get_item(self, item_id: str) -> OpenItem | None:
        """``open_amount`` is the effective open balance. It can be below zero when the source
        reports a settlement the ledger approved but has not yet marked as posted; it is
        reported as is rather than clamped, so the discrepancy stays visible."""
        row = self._ctx.row(
            """SELECT o.record, e.effective_open_minor
                 FROM ledger.open_items o
                 JOIN ledger.item_effective_open e ON e.item_id = o.item_id
                WHERE o.workspace_id = %(ws)s AND o.item_id = %(id)s""",
            {"ws": self._ctx.ws, "id": item_id},
        )
        return None if row is None else decode_item(row["record"], row["effective_open_minor"])

    def get_counterparty(self, counterparty_id: str) -> Counterparty | None:
        row = self._ctx.row(
            "SELECT record FROM ledger.counterparties WHERE workspace_id = %(ws)s "
            "AND counterparty_id = %(id)s",
            {"ws": self._ctx.ws, "id": counterparty_id},
        )
        return None if row is None else decode(Counterparty, row["record"])

    def close_items(self, item_ids: Sequence[str]) -> UpsertSummary:
        """New version with source open balance zero for each still-open item. The version is
        derived from the previous one, so it differs from every version the source reported and
        closing twice is a no-op."""
        if not item_ids:
            return UpsertSummary()
        _unique_ids(list(item_ids), "item")
        rows = self._ctx.rows(
            """SELECT record FROM ledger.open_items
                WHERE workspace_id = %(ws)s AND item_id = ANY(%(ids)s) ORDER BY item_id""",
            {"ws": self._ctx.ws, "ids": sorted(item_ids)},
        )
        closing = [
            replace(
                item,
                open_amount=Money(0, item.open_amount.currency),
                version=closed_version(item.version),
            )
            for item in (decode(OpenItem, r["record"]) for r in rows)
            if item.open_amount.minor > 0
        ]
        summary = self.upsert_items(closing)
        return replace(summary, unchanged=summary.unchanged + len(item_ids) - len(closing))

    def find_item_by_source(
        self,
        system: SourceSystem,
        scope: str,
        external_id: str,
        *,
        external_type: str | None = None,
    ) -> OpenItem | None:
        """Without ``external_type`` the lookup must be unambiguous: QuickBooks numbers each
        entity type separately, so Invoice 12 and Bill 12 can coexist in one realm."""
        rows = self._ctx.rows(
            """SELECT o.record, e.effective_open_minor
                 FROM ledger.open_items o
                 JOIN ledger.item_effective_open e ON e.item_id = o.item_id
                WHERE o.workspace_id = %(ws)s AND o.source_system = %(sys)s
                  AND o.source_scope = %(scope)s AND o.external_id = %(ext)s
                  AND (%(etype)s::text IS NULL OR o.external_type = %(etype)s::text)
                ORDER BY o.external_type""",
            {
                "ws": self._ctx.ws,
                "sys": system.value,
                "scope": scope,
                "ext": external_id,
                "etype": external_type,
            },
        )
        if not rows:
            return None
        if len(rows) > 1:
            raise ConflictError(
                f"{len(rows)} items share external id {external_id!r} in {system.value}/{scope}; "
                "pass external_type"
            )
        return decode_item(rows[0]["record"], rows[0]["effective_open_minor"])

    def list_transactions(
        self,
        *,
        account_id: str | None = None,
        booked_from: date | None = None,
        booked_to: date | None = None,
        unmatched_only: bool = False,
        limit: int = 500,
        offset: int = 0,
    ) -> Sequence[BankTransaction]:
        rows = self._ctx.rows(
            """SELECT t.record FROM ledger.bank_transactions t
                WHERE t.workspace_id = %(ws)s
                  AND (%(acct)s::text IS NULL OR t.account_id = %(acct)s::text)
                  AND (%(from)s::date IS NULL OR t.booked_date >= %(from)s::date)
                  AND (%(to)s::date IS NULL OR t.booked_date <= %(to)s::date)
                  AND (NOT %(unmatched)s OR NOT EXISTS (
                        SELECT 1 FROM ledger.approved_transactions a WHERE a.txn_id = t.txn_id))
                ORDER BY t.booked_date, t.txn_id
                LIMIT %(limit)s OFFSET %(offset)s""",
            {
                "ws": self._ctx.ws,
                "acct": account_id,
                "from": booked_from,
                "to": booked_to,
                "unmatched": unmatched_only,
                "limit": max(0, min(limit, MAX_LIST_LIMIT)),
                "offset": max(0, offset),
            },
        )
        return [decode_txn(r["record"]) for r in rows]
