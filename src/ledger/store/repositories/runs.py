"""Reconciliation runs: creation, fenced state changes, engine input assembly, input snapshots
and result persistence."""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any, Final

import psycopg

from ledger.canonical import digest, to_canonical
from ledger.codec import decode
from ledger.contracts.store import (
    EventType,
    ExtractionRecord,
    ProposalState,
    RunRecord,
    RunScope,
    RunStatus,
    item_document_extraction_key,
    remittance_extraction_key,
    requires_two_approvals,
)
from ledger.domain import (
    Alias,
    AliasSource,
    Counterparty,
    EngineInput,
    ExceptionCase,
    ExtractedValue,
    ItemDocumentEvidence,
    PeriodLock,
    Proposal,
    RemittanceEvidence,
    RemittanceLine,
    RunResult,
)
from ledger.errors import ConflictError, DefectError, InputError, NotFound
from ledger.store.repositories._base import (
    Row,
    StoreContext,
    clip,
    jsonb,
    parse_uuid,
    translate_error,
    try_uuid,
    utc,
    utc_opt,
)
from ledger.store.repositories.documents import decode_extraction
from ledger.store.repositories.jobs import PostgresJobRepository
from ledger.store.repositories.rulesets import PostgresRulesetRepository
from ledger.store.repositories.sources import decode_item, decode_txn
from ledger.store.snapshot import decode_snapshot, encode_snapshot

MAX_LIST_LIMIT: Final = 500
# Field names an extractor may use for the payer of a remittance (compared case-insensitively
# with separators removed).
_PAYER_FIELDS: Final = frozenset({"payername", "payer"})

PROPOSAL_INSERT: Final = """
INSERT INTO ledger.proposals (proposal_uuid, workspace_id, run_id, content_key, txn_id,
    txn_version, txn_amount_minor, currency, direction, state, requires_two_approvals, manual,
    score_millibits, margin_millibits, body, created_at, updated_at)
VALUES (%(uuid)s, %(ws)s, %(run)s, %(key)s, %(txn)s, %(txn_version)s, %(amount)s, %(currency)s,
    %(direction)s, %(state)s, %(two)s, %(manual)s, %(score)s, %(margin)s, %(body)s, %(now)s,
    %(now)s)
ON CONFLICT (proposal_uuid) DO NOTHING
RETURNING proposal_uuid
"""

LINE_INSERT: Final = """
INSERT INTO ledger.proposal_lines (proposal_uuid, line_no, line_kind, item_id, item_version,
    adjustment_kind, rule_id, amount_minor, currency)
VALUES (%(uuid)s, %(no)s, %(kind)s, %(item)s, %(item_version)s, %(adj)s, %(rule)s, %(amount)s,
    %(currency)s)
"""

BALANCE_CONSTRAINTS: Final = ("ledger.proposals_balance", "ledger.proposal_lines_balance")


def _run(row: Row) -> RunRecord:
    return RunRecord(
        run_id=str(row["run_id"]),
        workspace_id=str(row["workspace_id"]),
        status=RunStatus(row["status"]),
        ruleset_id=row["ruleset_id"],
        scope=decode(RunScope, row["scope"]),
        mode=row["mode"],
        requested_by=row["requested_by"],
        created_at=utc(row["created_at"]),
        started_at=utc_opt(row["started_at"]),
        finished_at=utc_opt(row["finished_at"]),
        engine_version=row["engine_version"],
        algorithm_version=row["algorithm_version"],
        input_digest=row["input_digest"],
        output_digest=row["output_digest"],
        stats=row["stats"],
        error=row["error"],
    )


def proposal_line_params(proposal_uuid: uuid.UUID, proposal: Proposal) -> list[dict[str, Any]]:
    """Lines in a fixed order: allocations, then adjustments, numbered from 1."""
    allocations = [
        {
            "kind": "allocation",
            "item": alloc.item_id,
            "item_version": alloc.item_version,
            "adj": None,
            "rule": None,
            "amount": alloc.amount.minor,
            "currency": alloc.amount.currency,
        }
        for alloc in proposal.allocations
    ]
    adjustments = [
        {
            "kind": "adjustment",
            "item": adj.item_id,
            "item_version": None,
            "adj": adj.kind.value,
            "rule": adj.rule_id,
            "amount": adj.amount.minor,
            "currency": adj.amount.currency,
        }
        for adj in proposal.adjustments
    ]
    lines = allocations + adjustments
    return [{**line, "uuid": proposal_uuid, "no": no} for no, line in enumerate(lines, start=1)]


def proposal_params(
    ctx: StoreContext,
    *,
    proposal_uuid: uuid.UUID,
    run_id: uuid.UUID | None,
    proposal: Proposal,
    state: ProposalState,
    two_approvals: bool,
    manual: bool,
    now: datetime,
) -> dict[str, Any]:
    if proposal.txn_amount.minor == 0:
        raise InputError(f"proposal {proposal.proposal_id} has a zero transaction amount")
    return {
        "uuid": proposal_uuid,
        "ws": ctx.ws,
        "run": run_id,
        "key": proposal.proposal_id,
        "txn": proposal.txn_id,
        "txn_version": proposal.txn_version,
        "amount": proposal.txn_amount.minor,
        "currency": proposal.txn_amount.currency,
        "direction": proposal.direction.value,
        "state": state.value,
        "two": two_approvals,
        "manual": manual,
        "score": proposal.score_millibits,
        "margin": proposal.margin_millibits,
        "body": jsonb(proposal),
        "now": now,
    }


def check_references(ctx: StoreContext, txn_ids: Iterable[str], item_ids: Iterable[str]) -> None:
    """Every transaction and item a proposal names must exist in this workspace."""
    txns = sorted(set(txn_ids))
    items = sorted(set(item_ids))
    found_txns = {
        r["txn_id"]
        for r in ctx.rows(
            "SELECT txn_id FROM ledger.bank_transactions WHERE workspace_id = %(ws)s "
            "AND txn_id = ANY(%(ids)s)",
            {"ws": ctx.ws, "ids": txns},
        )
    }
    found_items = {
        r["item_id"]
        for r in ctx.rows(
            "SELECT item_id FROM ledger.open_items WHERE workspace_id = %(ws)s "
            "AND item_id = ANY(%(ids)s)",
            {"ws": ctx.ws, "ids": items},
        )
    }
    missing = [t for t in txns if t not in found_txns] + [i for i in items if i not in found_items]
    if missing:
        raise NotFound(f"referenced records not found in this workspace: {missing[:5]}")


def check_balance(ctx: StoreContext, what: str, *, engine_output: bool) -> None:
    """Run the deferred balance-identity triggers now, inside the call that wrote the lines.

    For engine output a violation is a defect (the engine's independent validator already
    passed it); for a human-built match it is an input error the preparer can correct."""
    try:
        ctx.check_deferred(*BALANCE_CONSTRAINTS)
    except psycopg.errors.CheckViolation as exc:
        message = f"{what} violates a proposal invariant: {exc.diag.message_primary}"
        if engine_output:
            raise DefectError(message) from exc
        raise InputError(message) from exc
    except psycopg.Error as exc:
        raise translate_error(exc) from exc


def _payer(values: Sequence[ExtractedValue]) -> ExtractedValue | None:
    for value in values:
        if value.field.lower().replace("_", "").replace(" ", "") in _PAYER_FIELDS:
            return value
    return None


def _latest(
    rows: Iterable[tuple[str, str, ExtractionRecord, datetime, str]],
) -> dict[tuple[str, str], ExtractionRecord]:
    """Keep the most recent extraction per (target, input); ties broken by extraction id."""
    best: dict[tuple[str, str], tuple[datetime, str, ExtractionRecord]] = {}
    for target, input_key, record, created, extraction_id in rows:
        key = (target, input_key)
        current = best.get(key)
        if current is None or (created, extraction_id) > (current[0], current[1]):
            best[key] = (created, extraction_id, record)
    return {key: value[2] for key, value in best.items()}


class PostgresRunRepository:
    def __init__(self, ctx: StoreContext, jobs: PostgresJobRepository) -> None:
        self._ctx = ctx
        self._jobs = jobs
        self._rulesets = PostgresRulesetRepository(ctx)

    # -- lifecycle ----------------------------------------------------------------------------

    def create(self, ruleset_id: str, scope: RunScope, mode: str) -> RunRecord:
        ctx = self._ctx
        ctx.lock_workspace()
        if self._rulesets.get(ruleset_id) is None:
            raise NotFound(f"rule set {ruleset_id!r} not found")
        self._check_scope(scope)
        run_id = uuid.uuid4()
        row = ctx.row(
            """INSERT INTO ledger.runs (run_id, workspace_id, status, ruleset_id, scope, mode,
                   requested_by, created_at)
               VALUES (%(id)s, %(ws)s, 'queued', %(ruleset)s, %(scope)s, %(mode)s, %(actor)s,
                   %(now)s)
               RETURNING *""",
            {
                "id": run_id,
                "ws": ctx.ws,
                "ruleset": ruleset_id,
                "scope": jsonb(scope),
                "mode": mode,
                "actor": ctx.actor.subject,
                "now": ctx.now(),
            },
        )
        if row is None:
            raise DefectError("run insert returned no row")
        ctx.emit(
            EventType.RUN_REQUESTED,
            {
                "run_id": str(run_id),
                "ruleset_id": ruleset_id,
                "scope": to_canonical(scope),
                "mode": mode,
            },
            (str(run_id),),
        )
        return _run(row)

    def _check_scope(self, scope: RunScope) -> None:
        if scope.booked_from and scope.booked_to and scope.booked_from > scope.booked_to:
            raise InputError("run scope: booked_from is after booked_to")
        if not scope.account_ids:
            return
        found = {
            r["account_id"]
            for r in self._ctx.rows(
                "SELECT account_id FROM ledger.bank_accounts WHERE workspace_id = %(ws)s "
                "AND account_id = ANY(%(ids)s)",
                {"ws": self._ctx.ws, "ids": list(scope.account_ids)},
            )
        }
        missing = sorted(set(scope.account_ids) - found)
        if missing:
            raise NotFound(f"bank accounts not found in this workspace: {missing}")

    def get(self, run_id: str) -> RunRecord | None:
        run_uuid = try_uuid(run_id)
        if run_uuid is None:
            return None
        row = self._ctx.row(
            "SELECT * FROM ledger.runs WHERE run_id = %(id)s AND workspace_id = %(ws)s",
            {"id": run_uuid, "ws": self._ctx.ws},
        )
        return None if row is None else _run(row)

    def list(self, *, limit: int = 50, offset: int = 0) -> Sequence[RunRecord]:
        rows = self._ctx.rows(
            """SELECT * FROM ledger.runs WHERE workspace_id = %(ws)s
                ORDER BY request_seq DESC LIMIT %(limit)s OFFSET %(offset)s""",
            {
                "ws": self._ctx.ws,
                "limit": max(0, min(limit, MAX_LIST_LIMIT)),
                "offset": max(0, offset),
            },
        )
        return [_run(r) for r in rows]

    def _lock_run(self, run_id: str) -> Row:
        row = self._ctx.row(
            "SELECT * FROM ledger.runs WHERE run_id = %(id)s AND workspace_id = %(ws)s FOR UPDATE",
            {"id": parse_uuid(run_id, "run"), "ws": self._ctx.ws},
        )
        if row is None:
            raise NotFound(f"run {run_id!r} not found")
        return row

    def mark_running(self, run_id: str, fence: int) -> RunRecord:
        """Fenced. Re-entering ``running`` is allowed: a worker that re-leased the job after a
        crash restarts the run; each start is audited with the fence it ran under."""
        ctx = self._ctx
        self._jobs.assert_run_fence(parse_uuid(run_id, "run"), fence)
        ctx.lock_workspace()
        row = self._lock_run(run_id)
        if row["status"] not in (RunStatus.QUEUED.value, RunStatus.RUNNING.value):
            raise ConflictError(f"run {run_id} is already {row['status']}")
        updated = ctx.row(
            "UPDATE ledger.runs SET status = 'running', started_at = %(now)s "
            "WHERE run_id = %(id)s RETURNING *",
            {"now": ctx.now(), "id": row["run_id"]},
        )
        if updated is None:
            raise NotFound(f"run {run_id!r} not found")
        ctx.emit(EventType.RUN_STARTED, {"run_id": run_id, "fence": fence}, (run_id,))
        return _run(updated)

    def mark_failed(self, run_id: str, error: str, fence: int) -> RunRecord:
        ctx = self._ctx
        self._jobs.assert_run_fence(parse_uuid(run_id, "run"), fence)
        ctx.lock_workspace()
        row = self._lock_run(run_id)
        if row["status"] == RunStatus.FAILED.value:
            return _run(row)
        if row["status"] == RunStatus.SUCCEEDED.value:
            raise ConflictError(f"run {run_id} already succeeded")
        message = clip(error, 2000)
        updated = ctx.row(
            """UPDATE ledger.runs SET status = 'failed', finished_at = %(now)s, error = %(err)s
                WHERE run_id = %(id)s RETURNING *""",
            {"now": ctx.now(), "err": message, "id": row["run_id"]},
        )
        if updated is None:
            raise NotFound(f"run {run_id!r} not found")
        ctx.emit(EventType.RUN_FAILED, {"run_id": run_id, "error": message}, (run_id,))
        return _run(updated)

    # -- engine input -------------------------------------------------------------------------

    def load_engine_input(self, scope: RunScope) -> EngineInput:
        """Current source state for ``scope``, with effective open balances.

        * transactions: posted and pending (the engine excludes pending visibly), booked on or
          before ``as_of`` and inside the optional booked window, with no approved allocation;
        * items: status open, issued on or before ``as_of``, effective open balance > 0, with
          ``open_amount`` = effective open balance;
        * counterparties referenced by those items, and their aliases;
        * remittance evidence: the latest succeeded extraction per (transaction, input) for
          remittance text attached to a transaction or a document linked to it;
        * item document evidence: the latest succeeded extraction per (item, linked document)
          that was validated against that item;
        * every period lock of the workspace.
        """
        ctx = self._ctx
        self._check_scope(scope)
        txn_rows = ctx.rows(
            """SELECT t.record FROM ledger.bank_transactions t
                WHERE t.workspace_id = %(ws)s AND t.status IN ('posted', 'pending')
                  AND (cardinality(%(accounts)s::text[]) = 0
                       OR t.account_id = ANY(%(accounts)s::text[]))
                  AND t.booked_date <= %(as_of)s
                  AND (%(from)s::date IS NULL OR t.booked_date >= %(from)s::date)
                  AND (%(to)s::date IS NULL OR t.booked_date <= %(to)s::date)
                  AND NOT EXISTS (
                    SELECT 1 FROM ledger.approved_transactions a WHERE a.txn_id = t.txn_id)
                ORDER BY t.txn_id""",
            {
                "ws": ctx.ws,
                "accounts": list(scope.account_ids),
                "as_of": scope.as_of,
                "from": scope.booked_from,
                "to": scope.booked_to,
            },
        )
        transactions = tuple(decode_txn(r["record"]) for r in txn_rows)
        item_rows = ctx.rows(
            """SELECT o.record, e.effective_open_minor
                 FROM ledger.open_items o
                 JOIN ledger.item_effective_open e ON e.item_id = o.item_id
                WHERE o.workspace_id = %(ws)s AND o.status = 'open'
                  AND e.effective_open_minor > 0
                  AND (o.record->>'issue_date')::date <= %(as_of)s
                ORDER BY o.item_id""",
            {"ws": ctx.ws, "as_of": scope.as_of},
        )
        items = tuple(decode_item(r["record"], r["effective_open_minor"]) for r in item_rows)
        cp_ids = sorted({i.counterparty_id for i in items})
        counterparties = tuple(
            decode(Counterparty, r["record"])
            for r in ctx.rows(
                "SELECT record FROM ledger.counterparties WHERE workspace_id = %(ws)s "
                "AND counterparty_id = ANY(%(ids)s) ORDER BY counterparty_id",
                {"ws": ctx.ws, "ids": cp_ids},
            )
        )
        aliases = tuple(
            Alias(
                counterparty_id=r["counterparty_id"],
                text=r["text"],
                source=AliasSource(r["source"]),
                provenance=r["provenance"],
            )
            for r in ctx.rows(
                """SELECT counterparty_id, text, source, provenance FROM ledger.aliases
                    WHERE workspace_id = %(ws)s AND counterparty_id = ANY(%(ids)s)
                    ORDER BY counterparty_id, text, source""",
                {"ws": ctx.ws, "ids": cp_ids},
            )
        )
        txn_ids = [t.txn_id for t in transactions]
        return EngineInput(
            as_of=scope.as_of,
            transactions=transactions,
            items=items,
            counterparties=counterparties,
            aliases=aliases,
            remittances=self._remittances(txn_ids),
            documents=self._item_documents([i.item_id for i in items]),
            period_locks=tuple(self._period_locks()),
        )

    def _period_locks(self) -> builtins.list[PeriodLock]:
        return [
            PeriodLock(locked_through=r["locked_through"], account_id=r["account_id"])
            for r in self._ctx.rows(
                """SELECT DISTINCT account_id, locked_through FROM ledger.period_locks
                    WHERE workspace_id = %(ws)s
                    ORDER BY account_id NULLS FIRST, locked_through""",
                {"ws": self._ctx.ws},
            )
        ]

    def _remittances(self, txn_ids: builtins.list[str]) -> tuple[RemittanceEvidence, ...]:
        if not txn_ids:
            return ()
        ctx = self._ctx
        # Remittance text attached to a transaction directly, and interpretations of documents
        # linked to it. A linked document is read in the currency of the payment it explains;
        # only its interpretation under that very key counts, so a document linked to payments
        # in two currencies never lends one interpretation to both.
        rows = ctx.rows(
            """SELECT x.txn_id AS target, x.input_sha256 AS input_key, x.result, x.created_at,
                      x.extraction_id, NULL::text AS document_id, NULL::text AS currency,
                      x.input_sha256
                 FROM ledger.extractions x
                WHERE x.workspace_id = %(ws)s AND x.status = 'succeeded'
                  AND x.txn_id = ANY(%(ids)s)
               UNION ALL
               SELECT l.target_id, x.document_id, x.result, x.created_at, x.extraction_id,
                      x.document_id, t.currency::text, x.input_sha256
                 FROM ledger.document_links l
                 JOIN ledger.bank_transactions t
                   ON t.workspace_id = l.workspace_id AND t.txn_id = l.target_id
                 JOIN ledger.extractions x
                   ON x.workspace_id = l.workspace_id AND x.document_id = l.document_id
                WHERE l.workspace_id = %(ws)s AND l.target_kind = 'transaction'
                  AND l.target_id = ANY(%(ids)s) AND x.status = 'succeeded'""",
            {"ws": ctx.ws, "ids": txn_ids},
        )
        latest = _latest(
            (
                r["target"],
                r["input_key"],
                decode_extraction(r["result"]),
                utc(r["created_at"]),
                str(r["extraction_id"]),
            )
            for r in rows
            if r["document_id"] is None
            or r["input_sha256"] == remittance_extraction_key(r["document_id"], r["currency"])
        )
        by_txn: dict[str, list[ExtractionRecord]] = {}
        for (txn_id, _), record in sorted(latest.items()):
            by_txn.setdefault(txn_id, []).append(record)
        evidence: list[RemittanceEvidence] = []
        for txn_id, records in sorted(by_txn.items()):
            lines: dict[str, RemittanceLine] = {}
            for record in records:
                for line in record.remittance_lines:
                    lines.setdefault(digest(line), line)
            payer = next((p for p in (_payer(r.values) for r in records) if p is not None), None)
            if lines or payer is not None:
                evidence.append(
                    RemittanceEvidence(
                        txn_id=txn_id,
                        lines=tuple(lines[k] for k in sorted(lines)),
                        payer_name=payer,
                    )
                )
        return tuple(evidence)

    def _item_documents(self, item_ids: builtins.list[str]) -> tuple[ItemDocumentEvidence, ...]:
        """Validated document evidence per (item, linked document).

        Only an extraction whose input key is ``item_document_extraction_key(document, item)``
        counts for that item: validation compared the document with that item alone. Joining
        on the document id would hand item A's verdict to every other item the document is
        linked to (before their own extraction ran, or when it could not run), and would let a
        newer extraction made for item B replace A's verdict.
        """
        if not item_ids:
            return ()
        ctx = self._ctx
        links = ctx.rows(
            """SELECT target_id, document_id FROM ledger.document_links
                WHERE workspace_id = %(ws)s AND target_kind = 'item'
                  AND target_id = ANY(%(ids)s)""",
            {"ws": ctx.ws, "ids": item_ids},
        )
        pair_by_key = {
            item_document_extraction_key(r["document_id"], r["target_id"]): (
                r["target_id"],
                r["document_id"],
            )
            for r in links
        }
        if not pair_by_key:
            return ()
        rows = ctx.rows(
            """SELECT x.input_sha256, x.document_id, x.result, x.created_at, x.extraction_id
                 FROM ledger.extractions x
                WHERE x.workspace_id = %(ws)s AND x.status = 'succeeded'
                  AND x.input_sha256 = ANY(%(keys)s)""",
            {"ws": ctx.ws, "keys": sorted(pair_by_key)},
        )
        latest = _latest(
            (
                *pair_by_key[r["input_sha256"]],
                decode_extraction(r["result"]),
                utc(r["created_at"]),
                str(r["extraction_id"]),
            )
            for r in rows
            if r["document_id"] == pair_by_key[r["input_sha256"]][1]
        )
        return tuple(
            ItemDocumentEvidence(item_id=item_id, document_id=document_id, values=record.values)
            for (item_id, document_id), record in sorted(latest.items())
            if record.values
        )

    # -- snapshots ----------------------------------------------------------------------------

    def store_input_snapshot(self, run_id: str, engine_input: EngineInput) -> str:
        """Idempotent for the same input; a different input for the same run is a conflict
        (snapshots are insert-only). Not audited by itself: its digest is part of the
        RUN_SUCCEEDED event, which is what binds a result to its input."""
        ctx = self._ctx
        ctx.lock_workspace()
        self._lock_run(run_id)
        snapshot = encode_snapshot(engine_input)
        run_uuid = parse_uuid(run_id, "run")
        existing = ctx.row(
            "SELECT input_digest FROM ledger.run_inputs WHERE run_id = %(id)s", {"id": run_uuid}
        )
        if existing is not None:
            if existing["input_digest"] != snapshot.digest:
                raise ConflictError(f"run {run_id} already has a different input snapshot")
            return snapshot.digest
        ctx.execute(
            """INSERT INTO ledger.run_inputs (run_id, input_digest, body, created_at)
               VALUES (%(id)s, %(digest)s, %(body)s, %(now)s)""",
            {"id": run_uuid, "digest": snapshot.digest, "body": snapshot.body, "now": ctx.now()},
        )
        return snapshot.digest

    def input_snapshot(self, run_id: str) -> EngineInput:
        row = self._ctx.row(
            """SELECT i.input_digest, i.body FROM ledger.run_inputs i
                 JOIN ledger.runs r ON r.run_id = i.run_id
                WHERE i.run_id = %(id)s AND r.workspace_id = %(ws)s""",
            {"id": parse_uuid(run_id, "run"), "ws": self._ctx.ws},
        )
        if row is None:
            raise NotFound(f"run {run_id!r} has no input snapshot")
        return decode_snapshot(row["body"], row["input_digest"])

    # -- results ------------------------------------------------------------------------------

    def persist_result(self, run_id: str, result: RunResult, fence: int) -> RunRecord:
        """Fenced, idempotent persistence of a run's proposals and exceptions.

        Order: fence check under the job row lock (a worker whose lease was taken over writes
        nothing), workspace lock, run row lock. Proposal ids are ``uuid5(run_id, proposal_id)``
        so a retry after an ambiguous commit finds the same rows; a run that already succeeded
        with the same output digest is returned unchanged.

        Earlier runs' OPEN proposals for the transactions this run decided become SUPERSEDED,
        their PARTIALLY_APPROVED ones STALE (the state machine has no partially_approved ->
        superseded edge, and a half-approved match must not stay approvable next to a newer
        proposal), and their OPEN exceptions SUPERSEDED. If a *newer* run already succeeded for
        a transaction, this run's output for it is stored as superseded right away.
        """
        ctx = self._ctx
        run_uuid = parse_uuid(run_id, "run")
        self._jobs.assert_run_fence(run_uuid, fence)
        ctx.lock_workspace()
        run = self._lock_run(run_id)
        if run["status"] == RunStatus.SUCCEEDED.value:
            if run["output_digest"] == result.output_digest:
                return _run(run)
            raise ConflictError(f"run {run_id} already succeeded with a different result")
        if run["status"] != RunStatus.RUNNING.value:
            raise ConflictError(f"run {run_id} is {run['status']}, not running")
        if result.ruleset_id != run["ruleset_id"]:
            raise DefectError(
                f"result was computed with rule set {result.ruleset_id}, run uses "
                f"{run['ruleset_id']}"
            )
        snapshot = ctx.row(
            "SELECT input_digest FROM ledger.run_inputs WHERE run_id = %(id)s", {"id": run_uuid}
        )
        if snapshot is not None and snapshot["input_digest"] != result.input_digest:
            raise DefectError(
                f"result input digest {result.input_digest[:12]} differs from the stored "
                f"snapshot {snapshot['input_digest'][:12]}"
            )
        approval = self._rulesets.parsed(run["ruleset_id"]).approval
        check_references(
            ctx,
            [p.txn_id for p in result.proposals]
            + [t for e in result.exceptions for t in e.txn_ids],
            [a.item_id for p in result.proposals for a in p.allocations],
        )
        now = ctx.now()
        covered_txns = sorted(
            {p.txn_id for p in result.proposals} | {t for e in result.exceptions for t in e.txn_ids}
        )
        item_only_items = sorted(
            {i for e in result.exceptions if not e.txn_ids for i in e.item_ids}
        )
        order = {"seq": run["request_seq"], "run": run_uuid}
        newer_txns = self._txns_decided_by_newer_runs(covered_txns, order)

        proposal_rows: list[dict[str, Any]] = []
        line_rows: list[dict[str, Any]] = []
        for proposal in sorted(result.proposals, key=lambda p: p.proposal_id):
            proposal_uuid = uuid.uuid5(run_uuid, proposal.proposal_id)
            state = (
                ProposalState.SUPERSEDED if proposal.txn_id in newer_txns else ProposalState.OPEN
            )
            proposal_rows.append(
                proposal_params(
                    ctx,
                    proposal_uuid=proposal_uuid,
                    run_id=run_uuid,
                    proposal=proposal,
                    state=state,
                    two_approvals=requires_two_approvals(proposal, approval),
                    manual=False,
                    now=now,
                )
            )
            line_rows.extend(proposal_line_params(proposal_uuid, proposal))
        try:
            ctx.executemany(PROPOSAL_INSERT, proposal_rows)
            ctx.executemany(LINE_INSERT, line_rows)
            ctx.executemany(
                """INSERT INTO ledger.exceptions (exception_uuid, workspace_id, run_id,
                       content_key, kind, state, body, created_at)
                   VALUES (%(uuid)s, %(ws)s, %(run)s, %(key)s, %(kind)s, %(state)s, %(body)s,
                       %(now)s)
                   ON CONFLICT (exception_uuid) DO NOTHING""",
                [
                    self._exception_params(case, run_uuid, newer_txns, now)
                    for case in sorted(result.exceptions, key=lambda e: e.exception_id)
                ],
            )
        except psycopg.Error as exc:
            raise translate_error(exc) from exc
        check_balance(ctx, f"run {run_id} output", engine_output=True)

        superseded = [
            str(r["proposal_uuid"])
            for r in ctx.rows(
                """UPDATE ledger.proposals p SET state = 'superseded', updated_at = %(now)s
                     FROM ledger.runs r
                    WHERE p.run_id = r.run_id AND p.workspace_id = %(ws)s AND p.state = 'open'
                      AND p.txn_id = ANY(%(txns)s) AND p.run_id <> %(run)s
                      AND r.request_seq < %(seq)s
                RETURNING p.proposal_uuid""",
                {**order, "ws": ctx.ws, "now": now, "txns": covered_txns},
            )
        ]
        staled = ctx.rows(
            """UPDATE ledger.proposals p SET state = 'stale', updated_at = %(now)s
                 FROM ledger.runs r
                WHERE p.run_id = r.run_id AND p.workspace_id = %(ws)s
                  AND p.state = 'partially_approved'
                  AND p.txn_id = ANY(%(txns)s) AND p.run_id <> %(run)s
                  AND r.request_seq < %(seq)s
            RETURNING p.proposal_uuid, p.txn_id""",
            {**order, "ws": ctx.ws, "now": now, "txns": covered_txns},
        )
        superseded_exceptions = [
            str(r["exception_uuid"])
            for r in ctx.rows(
                """UPDATE ledger.exceptions e SET state = 'superseded'
                     FROM ledger.runs r
                    WHERE e.run_id = r.run_id AND e.workspace_id = %(ws)s AND e.state = 'open'
                      AND e.run_id <> %(run)s
                      AND r.request_seq < %(seq)s
                      AND ((e.body->'txn_ids') ?| %(txns)s::text[]
                           OR (jsonb_array_length(e.body->'txn_ids') = 0
                               AND (e.body->'item_ids') ?| %(items)s::text[]))
                RETURNING e.exception_uuid""",
                {**order, "ws": ctx.ws, "txns": covered_txns, "items": item_only_items},
            )
        ]
        for row in staled:
            ctx.emit(
                EventType.PROPOSAL_STALE,
                {
                    "proposal_uuid": str(row["proposal_uuid"]),
                    "txn_id": row["txn_id"],
                    "reason": f"superseded by run {run_id} before its second approval",
                },
                (str(row["proposal_uuid"]), row["txn_id"]),
            )
        updated = ctx.row(
            """UPDATE ledger.runs
                  SET status = 'succeeded', finished_at = %(now)s, engine_version = %(engine)s,
                      algorithm_version = %(algorithm)s, input_digest = %(input)s,
                      output_digest = %(output)s, stats = %(stats)s, error = NULL
                WHERE run_id = %(id)s RETURNING *""",
            {
                "now": now,
                "engine": result.engine_version,
                "algorithm": result.algorithm_version,
                "input": result.input_digest,
                "output": result.output_digest,
                "stats": jsonb(result.stats),
                "id": run_uuid,
            },
        )
        if updated is None:
            raise NotFound(f"run {run_id!r} not found")
        ctx.emit(
            EventType.RUN_SUCCEEDED,
            {
                "run_id": run_id,
                "ruleset_id": result.ruleset_id,
                "engine_version": result.engine_version,
                "algorithm_version": result.algorithm_version,
                "input_digest": result.input_digest,
                "output_digest": result.output_digest,
                "proposals": len(result.proposals),
                "exceptions": len(result.exceptions),
                "superseded_proposals": superseded,
                "stale_proposals": [str(r["proposal_uuid"]) for r in staled],
                "superseded_exceptions": superseded_exceptions,
            },
            [run_id, *superseded, *(str(r["proposal_uuid"]) for r in staled)],
        )
        return _run(updated)

    def _exception_params(
        self, case: ExceptionCase, run_uuid: uuid.UUID, newer_txns: set[str], now: datetime
    ) -> dict[str, Any]:
        state = "superseded" if newer_txns.intersection(case.txn_ids) else "open"
        return {
            "uuid": uuid.uuid5(run_uuid, "exception:" + case.exception_id),
            "ws": self._ctx.ws,
            "run": run_uuid,
            "key": case.exception_id,
            "kind": case.kind.value,
            "state": state,
            "body": jsonb(case),
            "now": now,
        }

    def _txns_decided_by_newer_runs(
        self, txn_ids: builtins.list[str], order: dict[str, Any]
    ) -> set[str]:
        if not txn_ids:
            return set()
        rows = self._ctx.rows(
            """SELECT p.txn_id FROM ledger.proposals p JOIN ledger.runs r ON r.run_id = p.run_id
                WHERE r.workspace_id = %(ws)s AND r.status = 'succeeded'
                  AND r.request_seq > %(seq)s
                  AND p.txn_id = ANY(%(txns)s)
               UNION
               SELECT t.txn_id
                 FROM ledger.exceptions e JOIN ledger.runs r ON r.run_id = e.run_id,
                      jsonb_array_elements_text(e.body->'txn_ids') AS t(txn_id)
                WHERE r.workspace_id = %(ws)s AND r.status = 'succeeded'
                  AND r.request_seq > %(seq)s
                  AND t.txn_id = ANY(%(txns)s)""",
            {**order, "ws": self._ctx.ws, "txns": txn_ids},
        )
        return {r["txn_id"] for r in rows}
