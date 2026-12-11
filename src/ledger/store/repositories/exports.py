"""Exports of approved proposals and posting confirmation.

An export item's idempotency key is a pure function of (proposal, export kind) and unique in
the database, so one proposal can be exported through one channel exactly once: the QuickBooks
``requestid`` of every retry is the same, and a second export of the same proposal through the
same channel is refused rather than risking a second posting.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Final

import psycopg

from ledger.codec import decode
from ledger.contracts.store import (
    EventType,
    ExportItemRecord,
    ExportItemStatus,
    ExportKind,
    ExportRecord,
    ProposalState,
    check_transition,
    export_idempotency_key,
)
from ledger.domain import Proposal
from ledger.errors import ConflictError, InputError, NotFound
from ledger.store.repositories._base import (
    Row,
    StoreContext,
    clip,
    parse_uuid,
    translate_error,
    try_uuid,
    utc,
)

MAX_EXPORT_LIST: Final = 500


def _item(row: Row) -> ExportItemRecord:
    return ExportItemRecord(
        export_id=str(row["export_id"]),
        proposal_uuid=str(row["proposal_uuid"]),
        idempotency_key=row["idempotency_key"],
        status=ExportItemStatus(row["status"]),
        external_ref=row["external_ref"],
        error=row["error"],
        attempts=int(row["attempts"]),
    )


class PostgresExportRepository:
    def __init__(self, ctx: StoreContext) -> None:
        self._ctx = ctx

    def create(self, kind: ExportKind, proposal_uuids: Sequence[str]) -> ExportRecord:
        ctx = self._ctx
        if not proposal_uuids:
            raise InputError("an export needs at least one proposal")
        ctx.lock_workspace()
        ids = sorted({parse_uuid(p, "proposal") for p in proposal_uuids})
        rows = ctx.rows(
            """SELECT proposal_uuid, state, body FROM ledger.proposals
                WHERE workspace_id = %(ws)s AND proposal_uuid = ANY(%(ids)s)
                ORDER BY proposal_uuid FOR UPDATE""",
            {"ws": ctx.ws, "ids": ids},
        )
        found = {r["proposal_uuid"]: r for r in rows}
        missing = [str(i) for i in ids if i not in found]
        if missing:
            raise NotFound(f"proposals not found: {missing[:5]}")
        for pid, row in found.items():
            check_transition(ProposalState(row["state"]), ProposalState.EXPORTED)
            if kind is ExportKind.QBO_API and decode(Proposal, row["body"]).adjustments:
                # Adjustments would need journal entries; ledger does not create GL entries.
                raise ConflictError(
                    f"proposal {pid} has adjustments and can only be exported as a file"
                )
        # Earlier items of the same proposal and kind that ended FAILED or STALE returned the
        # proposal to review; a new export of it is a new request with its own key.
        attempts = {
            r["proposal_uuid"]: int(r["n"])
            for r in ctx.rows(
                """SELECT i.proposal_uuid, count(*) AS n
                     FROM ledger.export_items i
                     JOIN ledger.exports e ON e.export_id = i.export_id
                    WHERE e.workspace_id = %(ws)s AND e.kind = %(kind)s
                      AND i.proposal_uuid = ANY(%(ids)s) AND i.status IN ('failed', 'stale')
                    GROUP BY i.proposal_uuid""",
                {"ws": ctx.ws, "kind": kind.value, "ids": ids},
            )
        }
        export_id = uuid.uuid4()
        now = ctx.now()
        ctx.execute(
            """INSERT INTO ledger.exports (export_id, workspace_id, kind, created_by, created_at)
               VALUES (%(id)s, %(ws)s, %(kind)s, %(actor)s, %(now)s)""",
            {
                "id": export_id,
                "ws": ctx.ws,
                "kind": kind.value,
                "actor": ctx.actor.subject,
                "now": now,
            },
        )
        try:
            ctx.executemany(
                """INSERT INTO ledger.export_items (export_id, proposal_uuid, idempotency_key,
                       status, attempts, updated_at)
                   VALUES (%(export)s, %(p)s, %(key)s, 'pending', 0, %(now)s)""",
                [
                    {
                        "export": export_id,
                        "p": pid,
                        "key": export_idempotency_key(str(pid), kind, attempts.get(pid, 0)),
                        "now": now,
                    }
                    for pid in ids
                ],
            )
        except psycopg.errors.UniqueViolation as exc:
            raise ConflictError(
                f"a proposal in this request was already exported as {kind.value}; its "
                "idempotency key is spent and it cannot be exported through the same channel "
                "again"
            ) from exc
        except psycopg.Error as exc:
            raise translate_error(exc) from exc
        ctx.execute(
            "UPDATE ledger.proposals SET state = 'exported', updated_at = %(now)s "
            "WHERE proposal_uuid = ANY(%(ids)s)",
            {"now": now, "ids": ids},
        )
        ctx.emit(
            EventType.EXPORT_CREATED,
            {
                "export_id": str(export_id),
                "kind": kind.value,
                "proposal_uuids": [str(i) for i in ids],
            },
            [str(export_id), *(str(i) for i in ids)],
        )
        record = self.get(str(export_id))
        if record is None:
            raise NotFound(f"export {export_id} not found")
        return record

    def get(self, export_id: str) -> ExportRecord | None:
        eid = try_uuid(export_id)
        if eid is None:
            return None
        ctx = self._ctx
        row = ctx.row(
            "SELECT * FROM ledger.exports WHERE export_id = %(id)s AND workspace_id = %(ws)s",
            {"id": eid, "ws": ctx.ws},
        )
        if row is None:
            return None
        items = ctx.rows(
            "SELECT * FROM ledger.export_items WHERE export_id = %(id)s ORDER BY proposal_uuid",
            {"id": eid},
        )
        return ExportRecord(
            export_id=str(row["export_id"]),
            workspace_id=str(row["workspace_id"]),
            kind=ExportKind(row["kind"]),
            created_by=row["created_by"],
            created_at=utc(row["created_at"]),
            items=tuple(_item(i) for i in items),
        )

    def list(self, *, limit: int = 50, offset: int = 0) -> Sequence[ExportRecord]:
        if not 1 <= limit <= MAX_EXPORT_LIST or offset < 0:
            raise InputError(f"limit must be 1..{MAX_EXPORT_LIST} and offset >= 0")
        ctx = self._ctx
        rows = ctx.rows(
            """SELECT export_id FROM ledger.exports WHERE workspace_id = %(ws)s
                ORDER BY created_at DESC, export_id DESC LIMIT %(limit)s OFFSET %(offset)s""",
            {"ws": ctx.ws, "limit": limit, "offset": offset},
        )
        records = [self.get(str(r["export_id"])) for r in rows]
        return [r for r in records if r is not None]

    def lock_item(self, export_id: str, proposal_uuid: str) -> ExportItemRecord:
        """Coordination lock (taken before the workspace lock), so a posting worker can hold it
        across the provider call without blocking other writers of the workspace."""
        return _item(self._locked_item(export_id, proposal_uuid))

    def _locked_item(self, export_id: str, proposal_uuid: str) -> Row:
        row = self._ctx.row(
            """SELECT i.* FROM ledger.export_items i
                 JOIN ledger.exports e ON e.export_id = i.export_id
                WHERE i.export_id = %(e)s AND i.proposal_uuid = %(p)s AND e.workspace_id = %(ws)s
                  FOR UPDATE OF i""",
            {
                "e": parse_uuid(export_id, "export"),
                "p": parse_uuid(proposal_uuid, "proposal"),
                "ws": self._ctx.ws,
            },
        )
        if row is None:
            raise NotFound(f"export item {export_id}/{proposal_uuid} not found")
        return row

    def mark_item(
        self,
        export_id: str,
        proposal_uuid: str,
        status: ExportItemStatus,
        *,
        external_ref: str | None = None,
        error: str | None = None,
    ) -> ExportItemRecord:
        ctx = self._ctx
        row = self._locked_item(export_id, proposal_uuid)
        current = ExportItemStatus(row["status"])
        if status is ExportItemStatus.PENDING:
            raise InputError("an export item can only be marked posted, failed or stale")
        if current is not ExportItemStatus.PENDING:
            if current is status and row["external_ref"] == external_ref:
                return _item(row)  # replay of an already recorded outcome
            raise ConflictError(f"export item is already {current.value}")
        if status is ExportItemStatus.POSTED and not external_ref:
            raise InputError("a posted export item needs the external reference it created")
        ctx.lock_workspace()
        proposal = ctx.row(
            "SELECT state, txn_id FROM ledger.proposals WHERE proposal_uuid = %(p)s FOR UPDATE",
            {"p": row["proposal_uuid"]},
        )
        if proposal is None:
            raise NotFound(f"proposal {proposal_uuid!r} not found")
        now = ctx.now()
        target = (
            ProposalState.POSTED if status is ExportItemStatus.POSTED else ProposalState.APPROVED
        )
        current_state = ProposalState(proposal["state"])
        if current_state is not target:
            check_transition(current_state, target)
            ctx.execute(
                "UPDATE ledger.proposals SET state = %(s)s, updated_at = %(now)s "
                "WHERE proposal_uuid = %(p)s",
                {"s": target.value, "now": now, "p": row["proposal_uuid"]},
            )
        updated = ctx.row(
            """UPDATE ledger.export_items
                  SET status = %(status)s, external_ref = %(ref)s, error = %(err)s,
                      attempts = attempts + 1, updated_at = %(now)s
                WHERE export_id = %(e)s AND proposal_uuid = %(p)s RETURNING *""",
            {
                "status": status.value,
                "ref": external_ref,
                "err": None if error is None else clip(error),
                "now": now,
                "e": row["export_id"],
                "p": row["proposal_uuid"],
            },
        )
        if updated is None:
            raise NotFound(f"export item {export_id}/{proposal_uuid} not found")
        if status is ExportItemStatus.POSTED:
            try:
                ctx.execute(
                    """INSERT INTO ledger.posting_marks (proposal_uuid, workspace_id, method,
                           external_ref, note, marked_by, marked_at)
                       VALUES (%(p)s, %(ws)s, 'api', %(ref)s, NULL, %(actor)s, %(now)s)""",
                    {
                        "p": row["proposal_uuid"],
                        "ws": ctx.ws,
                        "ref": external_ref,
                        "actor": ctx.actor.subject,
                        "now": now,
                    },
                )
            except psycopg.Error as exc:
                raise translate_error(exc) from exc
        ctx.emit(
            EventType.EXPORT_ITEM_POSTED
            if status is ExportItemStatus.POSTED
            else EventType.EXPORT_ITEM_FAILED,
            {
                "export_id": export_id,
                "proposal_uuid": proposal_uuid,
                "idempotency_key": row["idempotency_key"],
                "status": status.value,
                "external_ref": external_ref,
                "error": None if error is None else clip(error, 500),
                "proposal_state": target.value,
            },
            (export_id, proposal_uuid, proposal["txn_id"]),
        )
        return _item(updated)

    def mark_posted_manually(self, proposal_uuid: str, note: str | None) -> None:
        ctx = self._ctx
        ctx.lock_workspace()
        pid = parse_uuid(proposal_uuid, "proposal")
        proposal = ctx.row(
            "SELECT state, txn_id FROM ledger.proposals WHERE proposal_uuid = %(p)s "
            "AND workspace_id = %(ws)s FOR UPDATE",
            {"p": pid, "ws": ctx.ws},
        )
        if proposal is None:
            raise NotFound(f"proposal {proposal_uuid!r} not found")
        check_transition(ProposalState(proposal["state"]), ProposalState.POSTED)
        now = ctx.now()
        try:
            ctx.execute(
                """INSERT INTO ledger.posting_marks (proposal_uuid, workspace_id, method,
                       external_ref, note, marked_by, marked_at)
                   VALUES (%(p)s, %(ws)s, 'manual', NULL, %(note)s, %(actor)s, %(now)s)""",
                {"p": pid, "ws": ctx.ws, "note": note, "actor": ctx.actor.subject, "now": now},
            )
        except psycopg.errors.UniqueViolation as exc:
            raise ConflictError(f"proposal {proposal_uuid} already has a posting mark") from exc
        except psycopg.Error as exc:
            raise translate_error(exc) from exc
        ctx.execute(
            "UPDATE ledger.proposals SET state = 'posted', updated_at = %(now)s "
            "WHERE proposal_uuid = %(p)s",
            {"now": now, "p": pid},
        )
        # A pending file export of this proposal is fulfilled by the manual confirmation.
        ctx.execute(
            """UPDATE ledger.export_items SET status = 'posted', updated_at = %(now)s
                WHERE proposal_uuid = %(p)s AND status = 'pending'""",
            {"now": now, "p": pid},
        )
        ctx.emit(
            EventType.POSTING_MARKED,
            {
                "proposal_uuid": proposal_uuid,
                "txn_id": proposal["txn_id"],
                "method": "manual",
                "from": proposal["state"],
                "note": note,
            },
            (proposal_uuid, proposal["txn_id"]),
        )
