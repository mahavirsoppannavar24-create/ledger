"""Proposals, decisions, applied allocations, exceptions and period locks.

The approval path is: ``lock_for_decision`` (workspace lock, then the proposal, transaction and
item rows in id order) -> the application checks staleness and roles on the returned snapshot ->
``record_decision`` -> ``apply_allocations``. Because every writer takes the workspace lock
first, two approvals of overlapping proposals serialise; the second one sees the first one's
allocations (READ COMMITTED re-reads after the lock wait) and the database constraints reject
a double allocation even if the application skipped its own checks.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any, Final

import psycopg

from ledger.codec import decode
from ledger.contracts.store import (
    DecisionKind,
    DecisionRecord,
    EventType,
    ExceptionRecord,
    ExceptionResolution,
    ExceptionState,
    LockedProposal,
    ProposalFilter,
    ProposalRecord,
    ProposalState,
    check_transition,
)
from ledger.domain import ExceptionCase, PeriodLock, Proposal, TxnStatus
from ledger.errors import ConflictError, InputError, NotFound
from ledger.store.repositories._base import (
    Row,
    StoreContext,
    parse_uuid,
    translate_error,
    try_uuid,
    utc,
)
from ledger.store.repositories.runs import (
    LINE_INSERT,
    PROPOSAL_INSERT,
    check_balance,
    check_references,
    proposal_line_params,
    proposal_params,
)
from ledger.store.repositories.sources import decode_item, decode_txn

MAX_LIST_LIMIT: Final = 500
_ALLOCATION_CONSTRAINT: Final = "ledger.applied_allocations_within_open"


def _decision(row: Row) -> DecisionRecord:
    return DecisionRecord(
        decision_id=str(row["decision_id"]),
        proposal_uuid=str(row["proposal_uuid"]),
        kind=DecisionKind(row["kind"]),
        stage=int(row["stage"]),
        actor_subject=row["actor_subject"],
        reason=row["reason"],
        decided_at=utc(row["decided_at"]),
    )


def _exception(row: Row) -> ExceptionRecord:
    return ExceptionRecord(
        exception_uuid=str(row["exception_uuid"]),
        run_id=str(row["run_id"]),
        case=decode(ExceptionCase, row["body"]),
        state=ExceptionState(row["state"]),
        created_at=utc(row["created_at"]),
        resolution=None if row["resolution"] is None else ExceptionResolution(row["resolution"]),
        resolved_by=row["resolved_by"],
        resolution_note=row["resolution_note"],
    )


class PostgresReviewRepository:
    def __init__(self, ctx: StoreContext) -> None:
        self._ctx = ctx

    # -- reads --------------------------------------------------------------------------------

    def _records(self, rows: list[Row]) -> list[ProposalRecord]:
        if not rows:
            return []
        uuids = [r["proposal_uuid"] for r in rows]
        decisions: dict[uuid.UUID, list[DecisionRecord]] = {}
        for d in self._ctx.rows(
            """SELECT * FROM ledger.decisions WHERE proposal_uuid = ANY(%(ids)s)
                ORDER BY decided_at, stage, decision_id""",
            {"ids": uuids},
        ):
            decisions.setdefault(d["proposal_uuid"], []).append(_decision(d))
        return [
            ProposalRecord(
                proposal_uuid=str(r["proposal_uuid"]),
                run_id="" if r["run_id"] is None else str(r["run_id"]),
                proposal=decode(Proposal, r["body"]),
                state=ProposalState(r["state"]),
                requires_two_approvals=bool(r["requires_two_approvals"]),
                created_at=utc(r["created_at"]),
                decisions=tuple(decisions.get(r["proposal_uuid"], ())),
                manual=bool(r["manual"]),
            )
            for r in rows
        ]

    def list_proposals(self, flt: ProposalFilter) -> Sequence[ProposalRecord]:
        run_uuid = None
        if flt.run_id is not None:
            run_uuid = try_uuid(flt.run_id)
            if run_uuid is None:
                return []
        rows = self._ctx.rows(
            """SELECT p.* FROM ledger.proposals p
                 JOIN ledger.bank_transactions t ON t.txn_id = p.txn_id
                WHERE p.workspace_id = %(ws)s
                  AND (%(run)s::uuid IS NULL OR p.run_id = %(run)s::uuid)
                  AND (cardinality(%(states)s::text[]) = 0 OR p.state = ANY(%(states)s::text[]))
                  AND (%(acct)s::text IS NULL OR t.account_id = %(acct)s::text)
                  AND (%(min)s::integer IS NULL OR p.score_millibits >= %(min)s::integer)
                ORDER BY p.created_at, p.proposal_uuid
                LIMIT %(limit)s OFFSET %(offset)s""",
            {
                "ws": self._ctx.ws,
                "run": run_uuid,
                "states": [s.value for s in flt.states],
                "acct": flt.account_id,
                "min": flt.min_score_millibits,
                "limit": max(0, min(flt.limit, MAX_LIST_LIMIT)),
                "offset": max(0, flt.offset),
            },
        )
        return self._records(rows)

    def get_proposal(self, proposal_uuid: str) -> ProposalRecord | None:
        pid = try_uuid(proposal_uuid)
        if pid is None:
            return None
        rows = self._ctx.rows(
            "SELECT * FROM ledger.proposals WHERE proposal_uuid = %(id)s AND workspace_id = %(ws)s",
            {"id": pid, "ws": self._ctx.ws},
        )
        records = self._records(rows)
        return records[0] if records else None

    def _locked_row(self, proposal_uuid: str) -> Row:
        row = self._ctx.row(
            "SELECT * FROM ledger.proposals WHERE proposal_uuid = %(id)s "
            "AND workspace_id = %(ws)s FOR UPDATE",
            {"id": parse_uuid(proposal_uuid, "proposal"), "ws": self._ctx.ws},
        )
        if row is None:
            raise NotFound(f"proposal {proposal_uuid!r} not found")
        return row

    def _require_record(self, proposal_uuid: str) -> ProposalRecord:
        record = self.get_proposal(proposal_uuid)
        if record is None:
            raise NotFound(f"proposal {proposal_uuid!r} not found")
        return record

    # -- approval path ------------------------------------------------------------------------

    def lock_for_decision(self, proposal_uuid: str) -> LockedProposal:
        ctx = self._ctx
        ctx.lock_workspace()
        row = self._locked_row(proposal_uuid)
        proposal = decode(Proposal, row["body"])
        txn_row = ctx.row(
            "SELECT record, status, account_id FROM ledger.bank_transactions "
            "WHERE txn_id = %(id)s FOR UPDATE",
            {"id": proposal.txn_id},
        )
        item_ids = sorted(
            {a.item_id for a in proposal.allocations}
            | {a.item_id for a in proposal.adjustments if a.item_id is not None}
        )
        ctx.rows(
            "SELECT item_id FROM ledger.open_items WHERE item_id = ANY(%(ids)s) "
            "ORDER BY item_id FOR UPDATE",
            {"ids": item_ids},
        )
        items = {
            r["item_id"]: decode_item(r["record"], r["effective_open_minor"])
            for r in ctx.rows(
                """SELECT o.item_id, o.record, e.effective_open_minor
                     FROM ledger.open_items o
                     JOIN ledger.item_effective_open e ON e.item_id = o.item_id
                    WHERE o.item_id = ANY(%(ids)s)""",
                {"ids": item_ids},
            )
        }
        allocated = ctx.row(
            "SELECT 1 FROM ledger.approved_transactions WHERE txn_id = %(id)s",
            {"id": proposal.txn_id},
        )
        current_txn = None
        if txn_row is not None and txn_row["status"] != TxnStatus.REMOVED.value:
            current_txn = decode_txn(txn_row["record"])
        account = None if txn_row is None else txn_row["account_id"]
        locks = tuple(
            PeriodLock(locked_through=r["locked_through"], account_id=r["account_id"])
            for r in ctx.rows(
                """SELECT DISTINCT account_id, locked_through FROM ledger.period_locks
                    WHERE workspace_id = %(ws)s
                      AND (account_id IS NULL OR account_id = %(acct)s::text)
                    ORDER BY account_id NULLS FIRST, locked_through""",
                {"ws": ctx.ws, "acct": account},
            )
        )
        return LockedProposal(
            record=self._records([row])[0],
            current_txn=current_txn,
            current_items=dict(sorted(items.items())),
            txn_already_allocated=allocated is not None,
            period_locks=locks,
        )

    def record_decision(
        self,
        proposal_uuid: str,
        kind: DecisionKind,
        stage: int,
        reason: str | None,
        new_state: ProposalState,
    ) -> ProposalRecord:
        ctx = self._ctx
        ctx.lock_workspace()
        row = self._locked_row(proposal_uuid)
        current = ProposalState(row["state"])
        check_transition(current, new_state)
        two = bool(row["requires_two_approvals"])
        if stage not in (1, 2):
            raise InputError("decision stage must be 1 or 2")
        if kind is DecisionKind.REJECT and new_state is not ProposalState.REJECTED:
            raise ConflictError("a rejection must move the proposal to rejected")
        if kind is DecisionKind.APPROVE:
            expected = (
                {1: ProposalState.PARTIALLY_APPROVED, 2: ProposalState.APPROVED}
                if two
                else {1: ProposalState.APPROVED}
            )
            if expected.get(stage) is not new_state:
                raise ConflictError(
                    f"approval stage {stage} cannot move a proposal that requires "
                    f"{'two approvals' if two else 'one approval'} to {new_state.value}"
                )
        try:
            ctx.execute(
                """INSERT INTO ledger.decisions (decision_id, workspace_id, proposal_uuid, kind,
                       stage, actor_subject, reason, decided_at)
                   VALUES (%(id)s, %(ws)s, %(p)s, %(kind)s, %(stage)s, %(actor)s, %(reason)s,
                       %(now)s)""",
                {
                    "id": uuid.uuid4(),
                    "ws": ctx.ws,
                    "p": row["proposal_uuid"],
                    "kind": kind.value,
                    "stage": stage,
                    "actor": ctx.actor.subject,
                    "reason": reason,
                    "now": ctx.now(),
                },
            )
        except psycopg.errors.UniqueViolation as exc:
            if exc.diag.constraint_name == "decisions_one_approval_per_actor":
                raise ConflictError(
                    f"{ctx.actor.subject} already approved this proposal; the second approval "
                    "must come from a different person"
                ) from exc
            if exc.diag.constraint_name == "decisions_one_approval_per_stage":
                raise ConflictError(
                    f"approval stage {stage} of this proposal is already recorded"
                ) from exc
            raise translate_error(exc) from exc
        except psycopg.Error as exc:
            raise translate_error(exc) from exc
        ctx.execute(
            "UPDATE ledger.proposals SET state = %(state)s, updated_at = %(now)s "
            "WHERE proposal_uuid = %(id)s",
            {"state": new_state.value, "now": ctx.now(), "id": row["proposal_uuid"]},
        )
        ctx.emit(
            EventType.PROPOSAL_DECIDED,
            {
                "proposal_uuid": proposal_uuid,
                "txn_id": row["txn_id"],
                "decision": kind.value,
                "stage": stage,
                "from": current.value,
                "to": new_state.value,
                "reason": reason,
            },
            (proposal_uuid, row["txn_id"]),
        )
        return self._require_record(proposal_uuid)

    def apply_allocations(self, proposal_uuid: str) -> None:
        """Insert the approved transaction and its allocations, and check them immediately:
        the transaction primary key rejects a second allocation of the same transaction, the
        deferred trigger (fired here, not at commit) rejects allocations beyond an item's
        effective open balance. Audited by the PROPOSAL_DECIDED event of the approval."""
        ctx = self._ctx
        ctx.lock_workspace()
        row = self._locked_row(proposal_uuid)
        if row["state"] != ProposalState.APPROVED.value:
            raise ConflictError(f"proposal {proposal_uuid} is {row['state']}, not approved")
        proposal = decode(Proposal, row["body"])
        now = ctx.now()
        totals: dict[str, int] = {}
        for alloc in proposal.allocations:
            totals[alloc.item_id] = totals.get(alloc.item_id, 0) + alloc.amount.minor
        try:
            ctx.execute(
                """INSERT INTO ledger.approved_transactions (txn_id, workspace_id, proposal_uuid,
                       approved_at)
                   VALUES (%(txn)s, %(ws)s, %(p)s, %(now)s)""",
                {"txn": proposal.txn_id, "ws": ctx.ws, "p": row["proposal_uuid"], "now": now},
            )
        except psycopg.errors.UniqueViolation as exc:
            raise ConflictError(
                f"transaction {proposal.txn_id} is already allocated by an approved proposal"
            ) from exc
        except psycopg.Error as exc:
            raise translate_error(exc) from exc
        params: list[dict[str, Any]] = [
            {
                "p": row["proposal_uuid"],
                "item": item_id,
                "ws": ctx.ws,
                "amount": amount,
                "currency": proposal.txn_amount.currency,
                "now": now,
            }
            for item_id, amount in sorted(totals.items())
        ]
        try:
            ctx.executemany(
                """INSERT INTO ledger.applied_allocations (proposal_uuid, item_id, workspace_id,
                       amount_minor, currency, applied_at)
                   VALUES (%(p)s, %(item)s, %(ws)s, %(amount)s, %(currency)s, %(now)s)""",
                params,
            )
            ctx.check_deferred(_ALLOCATION_CONSTRAINT)
        except psycopg.errors.CheckViolation as exc:
            raise ConflictError(
                f"cannot apply proposal {proposal_uuid}: {exc.diag.message_primary}"
            ) from exc
        except psycopg.Error as exc:
            raise translate_error(exc) from exc

    def mark_stale(self, proposal_uuid: str, reason: str) -> None:
        ctx = self._ctx
        ctx.lock_workspace()
        row = self._locked_row(proposal_uuid)
        current = ProposalState(row["state"])
        if current is ProposalState.STALE:
            return
        check_transition(current, ProposalState.STALE)
        ctx.execute(
            "UPDATE ledger.proposals SET state = 'stale', updated_at = %(now)s "
            "WHERE proposal_uuid = %(id)s",
            {"now": ctx.now(), "id": row["proposal_uuid"]},
        )
        ctx.emit(
            EventType.PROPOSAL_STALE,
            {"proposal_uuid": proposal_uuid, "txn_id": row["txn_id"], "reason": reason},
            (proposal_uuid, row["txn_id"]),
        )

    def create_manual_proposal(
        self, proposal: Proposal, requires_two_approvals: bool
    ) -> ProposalRecord:
        ctx = self._ctx
        ctx.lock_workspace()
        check_references(ctx, [proposal.txn_id], [a.item_id for a in proposal.allocations])
        proposal_uuid = uuid.uuid4()
        try:
            ctx.row(
                PROPOSAL_INSERT,
                proposal_params(
                    ctx,
                    proposal_uuid=proposal_uuid,
                    run_id=None,
                    proposal=proposal,
                    state=ProposalState.OPEN,
                    two_approvals=requires_two_approvals,
                    manual=True,
                    now=ctx.now(),
                ),
            )
            ctx.executemany(LINE_INSERT, proposal_line_params(proposal_uuid, proposal))
        except psycopg.Error as exc:
            raise translate_error(exc) from exc
        check_balance(ctx, "manual proposal", engine_output=False)
        ctx.emit(
            EventType.MANUAL_MATCH_CREATED,
            {
                "proposal_uuid": str(proposal_uuid),
                "txn_id": proposal.txn_id,
                "allocations": [
                    {"item_id": a.item_id, "amount": a.amount} for a in proposal.allocations
                ],
                "adjustments": [
                    {"kind": a.kind.value, "rule_id": a.rule_id, "amount": a.amount}
                    for a in proposal.adjustments
                ],
                "requires_two_approvals": requires_two_approvals,
            },
            (str(proposal_uuid), proposal.txn_id),
        )
        return self._require_record(str(proposal_uuid))

    # -- exceptions ---------------------------------------------------------------------------

    def list_exceptions(
        self,
        *,
        run_id: str | None = None,
        state: ExceptionState | None = ExceptionState.OPEN,
        limit: int = 100,
        offset: int = 0,
    ) -> Sequence[ExceptionRecord]:
        run_uuid = None
        if run_id is not None:
            run_uuid = try_uuid(run_id)
            if run_uuid is None:
                return []
        rows = self._ctx.rows(
            """SELECT * FROM ledger.exceptions
                WHERE workspace_id = %(ws)s
                  AND (%(run)s::uuid IS NULL OR run_id = %(run)s::uuid)
                  AND (%(state)s::text IS NULL OR state = %(state)s::text)
                ORDER BY created_at, exception_uuid
                LIMIT %(limit)s OFFSET %(offset)s""",
            {
                "ws": self._ctx.ws,
                "run": run_uuid,
                "state": None if state is None else state.value,
                "limit": max(0, min(limit, MAX_LIST_LIMIT)),
                "offset": max(0, offset),
            },
        )
        return [_exception(r) for r in rows]

    def get_exception(self, exception_uuid: str) -> ExceptionRecord | None:
        eid = try_uuid(exception_uuid)
        if eid is None:
            return None
        row = self._ctx.row(
            "SELECT * FROM ledger.exceptions WHERE exception_uuid = %(id)s "
            "AND workspace_id = %(ws)s",
            {"id": eid, "ws": self._ctx.ws},
        )
        return None if row is None else _exception(row)

    def resolve_exception(
        self, exception_uuid: str, resolution: ExceptionResolution, note: str | None
    ) -> ExceptionRecord:
        ctx = self._ctx
        ctx.lock_workspace()
        row = ctx.row(
            "SELECT * FROM ledger.exceptions WHERE exception_uuid = %(id)s "
            "AND workspace_id = %(ws)s FOR UPDATE",
            {"id": parse_uuid(exception_uuid, "exception"), "ws": ctx.ws},
        )
        if row is None:
            raise NotFound(f"exception {exception_uuid!r} not found")
        if row["state"] != ExceptionState.OPEN.value:
            raise ConflictError(f"exception {exception_uuid} is {row['state']}, not open")
        updated = ctx.row(
            """UPDATE ledger.exceptions
                  SET state = 'resolved', resolution = %(res)s, resolved_by = %(actor)s,
                      resolution_note = %(note)s, resolved_at = %(now)s
                WHERE exception_uuid = %(id)s RETURNING *""",
            {
                "res": resolution.value,
                "actor": ctx.actor.subject,
                "note": note,
                "now": ctx.now(),
                "id": row["exception_uuid"],
            },
        )
        if updated is None:
            raise NotFound(f"exception {exception_uuid!r} not found")
        ctx.emit(
            EventType.EXCEPTION_RESOLVED,
            {
                "exception_uuid": exception_uuid,
                "kind": row["kind"],
                "resolution": resolution.value,
                "note": note,
            },
            (exception_uuid,),
        )
        return _exception(updated)

    # -- period locks -------------------------------------------------------------------------

    def lock_period(self, lock: PeriodLock) -> None:
        ctx = self._ctx
        ctx.lock_workspace()
        if lock.account_id is not None and (
            ctx.row(
                "SELECT 1 FROM ledger.bank_accounts WHERE account_id = %(a)s "
                "AND workspace_id = %(ws)s",
                {"a": lock.account_id, "ws": ctx.ws},
            )
            is None
        ):
            raise NotFound(f"bank account {lock.account_id!r} not found")
        ctx.execute(
            """INSERT INTO ledger.period_locks (workspace_id, account_id, locked_through,
                   locked_by, locked_at)
               VALUES (%(ws)s, %(a)s, %(through)s, %(actor)s, %(now)s)""",
            {
                "ws": ctx.ws,
                "a": lock.account_id,
                "through": lock.locked_through,
                "actor": ctx.actor.subject,
                "now": ctx.now(),
            },
        )
        ctx.emit(
            EventType.PERIOD_LOCKED,
            {"account_id": lock.account_id, "locked_through": lock.locked_through},
            () if lock.account_id is None else (lock.account_id,),
        )

    def period_locks(self) -> Sequence[PeriodLock]:
        return [
            PeriodLock(locked_through=r["locked_through"], account_id=r["account_id"])
            for r in self._ctx.rows(
                """SELECT DISTINCT account_id, locked_through FROM ledger.period_locks
                    WHERE workspace_id = %(ws)s
                    ORDER BY account_id NULLS FIRST, locked_through""",
                {"ws": self._ctx.ws},
            )
        ]
