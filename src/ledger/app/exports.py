"""Exports and posting of approved matches.

Two separately authorised paths, both requiring the ``poster`` role:

* **File export** (any approved proposal): a CSV and a JSON package with one line per allocation
  and per adjustment, carrying labels, rule ids, references and idempotency keys, for import by
  an accountant. A human later confirms the import with ``mark_posted``.
* **QuickBooks API export**: only with write-back enabled, the bank account mapped to a
  QuickBooks bank account, every item sourced from that QuickBooks company and no adjustments
  (ledger never invents journal entries). One POST_EXPORT job per proposal; the QuickBooks
  ``requestid`` is the export item's idempotency key, so a retry after a crash (even one after
  QuickBooks accepted the write) cannot create a second payment.

Nothing here moves money: a QuickBooks Payment/BillPayment records a bank movement that already
happened and was approved by a human.
"""

from __future__ import annotations

import csv
import io
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Final

from ledger.app.authz import Permission, require
from ledger.app.common import WORKER_ACTOR, find_counterparty, new_incident_id
from ledger.app.connections import with_qbo_access
from ledger.app.container import AppContainer
from ledger.app.failures import failure_message, is_defect, is_retryable
from ledger.canonical import canonical_json
from ledger.contracts.providers import PostingKind, PostingLine, PostingRequest
from ledger.contracts.store import (
    ConnectionStatus,
    DecisionKind,
    ExportItemStatus,
    ExportKind,
    ExportRecord,
    JobKind,
    Lease,
    ProposalRecord,
    ProposalState,
    UnitOfWork,
)
from ledger.domain import Actor, BankTransaction, Direction, OpenItem, SourceSystem
from ledger.errors import ConflictError, FencingError, InputError, NotFound
from ledger.money import Money

log = logging.getLogger("ledger.app.exports")

MAX_PROPOSALS_PER_EXPORT: Final = 500
EXPORT_FORMAT: Final = "ledger-export/1"
CSV_COLUMNS: Final = (
    "export_id",
    "export_kind",
    "proposal_uuid",
    "proposal_id",
    "line_type",
    "txn_id",
    "txn_booked_date",
    "txn_amount",
    "currency",
    "txn_description",
    "txn_reference",
    "item_id",
    "item_doc_number",
    "item_source_system",
    "item_external_type",
    "item_external_id",
    "item_counterparty_id",
    "amount",
    "settles_item",
    "adjustment_kind",
    "rule_id",
    "label",
    "approved_by",
    "idempotency_key",
)


def _decimal(value: Money) -> Decimal:
    return value.to_decimal()


def _unique(proposal_uuids: Sequence[str]) -> list[str]:
    uuids = list(dict.fromkeys(u.strip() for u in proposal_uuids if u.strip()))
    if not uuids:
        raise InputError("at least one proposal is required")
    if len(uuids) > MAX_PROPOSALS_PER_EXPORT:
        raise InputError(f"at most {MAX_PROPOSALS_PER_EXPORT} proposals per export")
    return uuids


def _approved(uow: UnitOfWork, proposal_uuid: str) -> ProposalRecord:
    record = uow.reviews.get_proposal(proposal_uuid)
    if record is None:
        raise NotFound(f"proposal {proposal_uuid} not found")
    if record.state is not ProposalState.APPROVED:
        raise ConflictError(
            f"proposal {proposal_uuid} is {record.state.value}; only approved proposals export",
            details={"proposal_uuid": proposal_uuid, "state": record.state.value},
        )
    return record


def create_export(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    *,
    kind: ExportKind,
    proposal_uuids: Sequence[str],
) -> ExportRecord:
    require(actor, Permission.EXPORT)
    uuids = _unique(proposal_uuids)
    if kind is ExportKind.QBO_API:
        c.require_qbo_writeback()
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        records = [_approved(uow, u) for u in uuids]
        if kind is ExportKind.QBO_API:
            for record in records:
                _check_writeback_eligible(uow, record)
        export = uow.exports.create(kind, uuids)
        if kind is ExportKind.QBO_API:
            for item in export.items:
                uow.jobs.enqueue(
                    JobKind.POST_EXPORT,
                    {"export_id": export.export_id, "proposal_uuid": item.proposal_uuid},
                    dedupe_key=f"post:{item.idempotency_key}",
                    max_attempts=8,
                )
    return export


def _check_writeback_eligible(uow: UnitOfWork, record: ProposalRecord) -> None:
    proposal = record.proposal
    if proposal.adjustments:
        raise InputError(
            f"proposal {record.proposal_uuid} has adjustments; use a file export (the API "
            "path never creates journal entries)",
            details={"proposal_uuid": record.proposal_uuid, "reason": "has_adjustments"},
        )
    txn = uow.sources.get_transaction(proposal.txn_id)
    if txn is None:
        raise ConflictError(f"transaction {proposal.txn_id} no longer exists")
    mapping = uow.connections.account_mapping(txn.account_id)
    if mapping is None:
        raise ConflictError(
            f"bank account {txn.account_id} is not mapped to a QuickBooks bank account",
            details={"account_id": txn.account_id, "reason": "account_not_mapped"},
        )
    connection = uow.connections.get(mapping.connection_id)
    if connection is None or connection.status is not ConnectionStatus.ACTIVE:
        raise ConflictError(f"QuickBooks connection {mapping.connection_id} is not active")
    for allocation in proposal.allocations:
        item = uow.sources.get_item(allocation.item_id)
        if (
            item is None
            or item.source.system is not SourceSystem.QBO
            or item.source.scope != connection.external_id
        ):
            raise InputError(
                f"item {allocation.item_id} does not come from the mapped QuickBooks company",
                details={"item_id": allocation.item_id, "reason": "item_not_from_company"},
            )


def get_export(c: AppContainer, actor: Actor, workspace_id: str, export_id: str) -> ExportRecord:
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        export = uow.exports.get(export_id)
    if export is None:
        raise NotFound(f"export {export_id} not found")
    return export


MAX_EXPORT_PAGE: Final = 200


def list_exports(
    c: AppContainer, actor: Actor, workspace_id: str, *, limit: int = 50, offset: int = 0
) -> Sequence[ExportRecord]:
    """Exports of the workspace, newest first."""
    require(actor, Permission.READ)
    if not 1 <= limit <= MAX_EXPORT_PAGE or offset < 0:
        raise InputError(f"limit must be 1..{MAX_EXPORT_PAGE} and offset >= 0")
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        return list(uow.exports.list(limit=limit, offset=offset))


def mark_posted(
    c: AppContainer, actor: Actor, workspace_id: str, proposal_uuid: str, *, note: str | None
) -> ProposalRecord:
    """Human confirmation that a file export was imported into the accounting system."""
    require(actor, Permission.MARK_POSTED)
    text = (note or "").strip() or None
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        record = uow.reviews.get_proposal(proposal_uuid)
        if record is None:
            raise NotFound(f"proposal {proposal_uuid} not found")
        if record.state not in (ProposalState.EXPORTED, ProposalState.APPROVED):
            raise ConflictError(
                f"proposal is {record.state.value}; only approved or exported proposals can be "
                "marked posted"
            )
        uow.exports.mark_posted_manually(proposal_uuid, text)
        updated = uow.reviews.get_proposal(proposal_uuid)
    if updated is None:
        raise NotFound(f"proposal {proposal_uuid} not found")
    return updated


# ============================================================================================
# Package (CSV + JSON)
# ============================================================================================


@dataclass(frozen=True, slots=True)
class ExportPackage:
    export_id: str
    csv: bytes
    json: bytes


def _csv_text(value: str) -> str:
    """Neutralise spreadsheet formula injection in free-text cells (bank descriptions are
    attacker-influenced): a leading formula character is escaped with an apostrophe."""
    if value and value[0] in "=+-@\t\r":
        return "'" + value
    return value


def _lines(
    export: ExportRecord,
    record: ProposalRecord,
    idempotency_key: str,
    txn: BankTransaction | None,
    items: dict[str, OpenItem],
) -> list[dict[str, Any]]:
    proposal = record.proposal
    approvers = sorted(
        {d.actor_subject for d in record.decisions if d.kind is DecisionKind.APPROVE}
    )
    common: dict[str, Any] = {
        "export_id": export.export_id,
        "export_kind": export.kind.value,
        "proposal_uuid": record.proposal_uuid,
        "proposal_id": proposal.proposal_id,
        "txn_id": proposal.txn_id,
        "txn_booked_date": txn.booked_date if txn else None,
        "txn_amount": _decimal(proposal.txn_amount),
        "currency": proposal.txn_amount.currency,
        "txn_description": txn.description if txn else None,
        "txn_reference": txn.reference if txn else None,
        "approved_by": approvers,
        "idempotency_key": idempotency_key,
    }
    lines: list[dict[str, Any]] = []
    for allocation in proposal.allocations:
        item = items.get(allocation.item_id)
        lines.append(
            {
                **common,
                "line_type": "allocation",
                "item_id": allocation.item_id,
                "item_doc_number": item.doc_number if item else None,
                "item_source_system": item.source.system.value if item else None,
                "item_external_type": item.source.external_type if item else None,
                "item_external_id": item.source.external_id if item else None,
                "item_counterparty_id": item.counterparty_id if item else None,
                "amount": _decimal(allocation.amount),
                "settles_item": allocation.settles_item,
                "adjustment_kind": None,
                "rule_id": None,
                "label": None,
            }
        )
    for adjustment in proposal.adjustments:
        item = items.get(adjustment.item_id) if adjustment.item_id else None
        lines.append(
            {
                **common,
                "line_type": "adjustment",
                "item_id": adjustment.item_id,
                "item_doc_number": item.doc_number if item else None,
                "item_source_system": item.source.system.value if item else None,
                "item_external_type": item.source.external_type if item else None,
                "item_external_id": item.source.external_id if item else None,
                "item_counterparty_id": item.counterparty_id if item else None,
                "amount": _decimal(adjustment.amount),
                "settles_item": None,
                "adjustment_kind": adjustment.kind.value,
                "rule_id": adjustment.rule_id,
                "label": adjustment.label,
            }
        )
    return lines


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, list):
        return _csv_text(" ".join(str(v) for v in value))
    return _csv_text(str(value))


def export_package(
    c: AppContainer, actor: Actor, workspace_id: str, export_id: str
) -> ExportPackage:
    """Rebuild the package from stored records. Deterministic: the same export yields the
    same bytes (lines ordered by proposal uuid, then allocations before adjustments)."""
    require(actor, Permission.READ)
    lines: list[dict[str, Any]] = []
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        export = uow.exports.get(export_id)
        if export is None:
            raise NotFound(f"export {export_id} not found")
        for entry in sorted(export.items, key=lambda i: i.proposal_uuid):
            record = uow.reviews.get_proposal(entry.proposal_uuid)
            if record is None:
                raise NotFound(f"proposal {entry.proposal_uuid} not found")
            txn = uow.sources.get_transaction(record.proposal.txn_id)
            wanted = {a.item_id for a in record.proposal.allocations} | {
                a.item_id for a in record.proposal.adjustments if a.item_id
            }
            items = {
                item_id: found
                for item_id in sorted(wanted)
                if (found := uow.sources.get_item(item_id)) is not None
            }
            lines.extend(_lines(export, record, entry.idempotency_key, txn, items))
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for line in lines:
        writer.writerow([_csv_cell(line[col]) for col in CSV_COLUMNS])
    document = {
        "format": EXPORT_FORMAT,
        "export_id": export.export_id,
        "kind": export.kind.value,
        "created_by": export.created_by,
        "created_at": export.created_at,
        "items": [
            {
                "proposal_uuid": i.proposal_uuid,
                "idempotency_key": i.idempotency_key,
                "status": i.status.value,
                "external_ref": i.external_ref,
            }
            for i in sorted(export.items, key=lambda i: i.proposal_uuid)
        ],
        "lines": lines,
    }
    return ExportPackage(
        export_id=export.export_id,
        csv=buffer.getvalue().encode("utf-8"),
        json=canonical_json(document),
    )


# ============================================================================================
# Worker: post to QuickBooks
# ============================================================================================


def _counterparty_external_id(uow: UnitOfWork, counterparty_id: str) -> str | None:
    """QuickBooks Customer/Vendor id of a counterparty (from its source reference)."""
    party = find_counterparty(uow, counterparty_id)
    if party is None or party.source is None or party.source.system is not SourceSystem.QBO:
        return None
    return party.source.external_id


@dataclass(frozen=True, slots=True)
class _Prepared:
    connection_id: str
    request: PostingRequest


def _prepare_posting(
    uow: UnitOfWork, export_id: str, proposal_uuid: str, idempotency_key: str, as_of: date
) -> _Prepared | str:
    """The posting request, or the reason the item is stale (string)."""
    record = uow.reviews.get_proposal(proposal_uuid)
    if record is None:
        raise NotFound(f"proposal {proposal_uuid} not found")
    proposal = record.proposal
    if proposal.adjustments:
        raise InputError("proposals with adjustments are never posted through the API")
    txn = uow.sources.get_transaction(proposal.txn_id)
    if txn is None:
        return "transaction no longer exists"
    mapping = uow.connections.account_mapping(txn.account_id)
    if mapping is None:
        raise ConflictError(f"bank account {txn.account_id} is no longer mapped")
    lines: list[PostingLine] = []
    party_ids: set[str] = set()
    for allocation in proposal.allocations:
        item = uow.sources.get_item(allocation.item_id)
        if item is None:
            return f"item {allocation.item_id} no longer exists"
        if item.version != allocation.item_version:
            return f"item {allocation.item_id} changed since approval"
        if item.source.system is not SourceSystem.QBO:
            raise InputError(f"item {allocation.item_id} is not a QuickBooks item")
        party_ids.add(item.counterparty_id)
        # Effective open = source open - approved allocations not yet reflected. This
        # proposal's own allocation is among them, so the QuickBooks balance expected now is
        # effective open + this allocation. Another approved, unposted allocation to the same
        # item makes the gateway see a different balance and report stale: nothing is written.
        lines.append(
            PostingLine(
                item_external_id=item.source.external_id,
                expected_sync_token=allocation.item_version,
                expected_open_balance=item.open_amount + allocation.amount,
                amount=allocation.amount,
            )
        )
    if len(party_ids) != 1:
        raise InputError("a QuickBooks payment settles items of exactly one customer or vendor")
    party = _counterparty_external_id(uow, next(iter(party_ids)))
    if party is None:
        raise ConflictError(
            "the counterparty record with its QuickBooks identity is not available",
            details={"reason": "counterparty_unavailable"},
        )
    request = PostingRequest(
        kind=(
            PostingKind.RECEIVE_PAYMENT
            if proposal.direction is Direction.RECEIVABLE
            else PostingKind.BILL_PAYMENT
        ),
        request_id=idempotency_key,
        party_external_id=party,
        bank_account_external_id=mapping.external_account_id,
        txn_date=txn.booked_date,
        total=abs(proposal.txn_amount),
        lines=tuple(lines),
        private_note=(
            f"ledger proposal {proposal.proposal_id} ({proposal_uuid}), bank transaction "
            f"{proposal.txn_id}, export {export_id}"
        ),
    )
    return _Prepared(mapping.connection_id, request)


def execute_post_export(c: AppContainer, lease: Lease) -> None:
    job = lease.job
    export_id = str(job.payload["export_id"])
    proposal_uuid = str(job.payload["proposal_uuid"])
    store = c.require_store()
    try:
        gateway = c.require_qbo_writeback()
        with store.unit_of_work(job.workspace_id, WORKER_ACTOR) as uow:
            entry = uow.exports.lock_item(export_id, proposal_uuid)
            if entry.status is not ExportItemStatus.PENDING:
                uow.jobs.complete(job.job_id, lease.fence)
                return
            prepared = _prepare_posting(
                uow, export_id, proposal_uuid, entry.idempotency_key, c.clock.now().date()
            )
            if isinstance(prepared, str):
                uow.exports.mark_item(
                    export_id, proposal_uuid, ExportItemStatus.STALE, error=prepared
                )
                uow.jobs.complete(job.job_id, lease.fence)
                return
        request = prepared.request
        # A 401 refreshes the token once and re-sends the same request id, which QuickBooks
        # deduplicates; nothing was written by the rejected attempt.
        result = with_qbo_access(
            c,
            job.workspace_id,
            prepared.connection_id,
            lambda access_token, realm_id: gateway.post(
                realm_id=realm_id, access_token=access_token, request=request
            ),
        )
        with store.unit_of_work(job.workspace_id, WORKER_ACTOR) as uow:
            if result.outcome == "posted":
                uow.exports.mark_item(
                    export_id,
                    proposal_uuid,
                    ExportItemStatus.POSTED,
                    external_ref=result.external_id,
                )
            else:
                uow.exports.mark_item(
                    export_id, proposal_uuid, ExportItemStatus.STALE, error=result.detail
                )
            uow.jobs.complete(job.job_id, lease.fence)
    except FencingError:
        raise
    except Exception as exc:
        final = not is_retryable(exc) or job.attempts >= job.max_attempts
        if not final:
            raise
        incident = new_incident_id() if is_defect(exc) else None
        message = failure_message(exc, incident)
        if incident is not None:
            log.error(
                "posting failed with a defect",
                exc_info=exc,
                extra={"incident_id": incident, "export_id": export_id, "job_id": job.job_id},
            )
        with store.unit_of_work(job.workspace_id, WORKER_ACTOR) as uow:
            uow.exports.mark_item(export_id, proposal_uuid, ExportItemStatus.FAILED, error=message)
            uow.jobs.fail(job.job_id, lease.fence, message, retryable=False)
