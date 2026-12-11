"""Hash-chained audit log; the chain is checked by ``verify_chain``."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from typing import Any, Final

import psycopg

from ledger.canonical import chain_hash, genesis_hash
from ledger.contracts.store import ChainVerification, EventRecord, NewEvent, event_body
from ledger.errors import ConflictError, DefectError
from ledger.store.repositories._base import Row, StoreContext, translate_error, utc

_VERIFY_BATCH: Final = 1000
MAX_LIST_LIMIT: Final = 1000


def _record(row: Row) -> EventRecord:
    body: str = row["body"]
    actor = json.loads(body).get("actor", {})
    return EventRecord(
        workspace_id=str(row["workspace_id"]),
        seq=int(row["seq"]),
        event_id=str(row["event_id"]),
        event_type=str(row["event_type"]),
        actor_subject=str(row["actor_subject"]),
        actor_roles=tuple(str(r) for r in actor.get("roles", ())),
        occurred_at=utc(row["occurred_at"]),
        body=body,
        prev_hash=bytes(row["prev_hash"]).hex(),
        hash=bytes(row["hash"]).hex(),
    )


class PostgresEventRepository:
    def __init__(self, ctx: StoreContext) -> None:
        self._ctx = ctx

    def append(self, event: NewEvent) -> EventRecord:
        ctx = self._ctx
        ctx.lock_workspace()
        head = ctx.row(
            "SELECT seq, hash FROM ledger.chain_heads WHERE workspace_id = %(ws)s FOR UPDATE",
            {"ws": ctx.ws},
        )
        if head is None:
            raise DefectError(f"workspace {ctx.ws} has no chain head")
        seq = int(head["seq"]) + 1
        prev = bytes(head["hash"])
        event_id = str(uuid.uuid4())
        occurred_at = ctx.now()
        body = event_body(
            workspace_id=ctx.ws_text,
            seq=seq,
            event_id=event_id,
            event=event,
            actor=ctx.actor,
            occurred_at=occurred_at,
        )
        digest = chain_hash(prev, body)
        try:
            row = ctx.row(
                """INSERT INTO ledger.events (workspace_id, seq, event_id, event_type,
                       actor_subject, occurred_at, subject_ids, body, payload, prev_hash, hash)
                   VALUES (%(ws)s, %(seq)s, %(event_id)s, %(event_type)s, %(actor)s,
                       %(occurred_at)s, %(subject_ids)s, %(body)s, '{}'::jsonb, %(prev)s,
                       %(hash)s)
                   RETURNING workspace_id, seq, event_id, event_type, actor_subject,
                       occurred_at, body, prev_hash, hash""",
                {
                    "ws": ctx.ws,
                    "seq": seq,
                    "event_id": event_id,
                    "event_type": event.event_type.value,
                    "actor": ctx.actor.subject,
                    "occurred_at": occurred_at,
                    "subject_ids": list(event.subject_ids),
                    "body": body.decode("utf-8"),
                    "prev": prev,
                    "hash": digest,
                },
            )
        except psycopg.errors.SerializationFailure as exc:
            # Cannot happen while we hold the head lock; if it does, the transaction is aborted
            # and the whole unit of work must be retried by the caller.
            raise ConflictError(
                f"audit chain moved during append: {exc.diag.message_primary}"
            ) from exc
        except psycopg.Error as exc:
            raise translate_error(exc) from exc
        if row is None:
            raise DefectError("event insert returned no row")
        return _record(row)

    def list(
        self,
        *,
        after_seq: int = 0,
        limit: int = 100,
        event_type: str | None = None,
        subject_id: str | None = None,
    ) -> Sequence[EventRecord]:
        limit = max(0, min(limit, MAX_LIST_LIMIT))
        rows = self._ctx.rows(
            """SELECT workspace_id, seq, event_id, event_type, actor_subject, occurred_at, body,
                      prev_hash, hash
                 FROM ledger.events
                WHERE workspace_id = %(ws)s AND seq > %(after)s
                  AND (%(type)s::text IS NULL OR event_type = %(type)s::text)
                  AND (%(subject)s::text IS NULL OR subject_ids @> ARRAY[%(subject)s::text])
                ORDER BY seq
                LIMIT %(limit)s""",
            {
                "ws": self._ctx.ws,
                "after": after_seq,
                "type": event_type,
                "subject": subject_id,
                "limit": limit,
            },
        )
        return [_record(r) for r in rows]

    def verify(self) -> ChainVerification:
        """Recompute the chain from the stored bodies in seq order, in Python, trusting nothing
        the database computed: not the trigger, not the stored hashes, not the head."""
        ctx = self._ctx
        ws = ctx.ws
        expected_prev = genesis_hash(ws)
        expected_seq = 1
        checked = 0

        def result(
            ok: bool, bad: int | None = None, problem: str | None = None
        ) -> ChainVerification:
            return ChainVerification(
                workspace_id=str(ws),
                events_checked=checked,
                head_seq=expected_seq - 1,
                head_hash=expected_prev.hex(),
                ok=ok,
                first_bad_seq=bad,
                problem=problem,
            )

        while True:
            rows = ctx.rows(
                """SELECT seq, event_id, event_type, actor_subject, body, prev_hash, hash,
                          subject_ids
                     FROM ledger.events WHERE workspace_id = %(ws)s AND seq >= %(from)s
                    ORDER BY seq LIMIT %(batch)s""",
                {"ws": ws, "from": expected_seq, "batch": _VERIFY_BATCH},
            )
            if not rows:
                break
            for row in rows:
                seq = int(row["seq"])
                if seq != expected_seq:
                    return result(False, expected_seq, f"sequence gap: expected {expected_seq}")
                problem = _check_row(row, ws, seq, expected_prev)
                if problem is not None:
                    return result(False, seq, problem)
                expected_prev = bytes(row["hash"])
                expected_seq += 1
                checked += 1
        head = ctx.row(
            "SELECT seq, hash FROM ledger.chain_heads WHERE workspace_id = %(ws)s", {"ws": ws}
        )
        if head is None:
            return result(False, None, "chain head is missing")
        if int(head["seq"]) != expected_seq - 1 or bytes(head["hash"]) != expected_prev:
            return result(
                False,
                expected_seq,
                f"chain head (seq {head['seq']}) does not match the last verified event "
                f"(seq {expected_seq - 1}): events were removed or the head was altered",
            )
        return result(True)


def _check_row(row: Row, ws: uuid.UUID, seq: int, expected_prev: bytes) -> str | None:
    body: str = row["body"]
    stored_prev = bytes(row["prev_hash"])
    if stored_prev != expected_prev:
        return "prev_hash does not link to the previous event"
    if chain_hash(expected_prev, body.encode("utf-8")) != bytes(row["hash"]):
        return "hash does not match sha256(prev_hash || body)"
    try:
        doc: dict[str, Any] = json.loads(body)
    except ValueError:
        return "body is not valid JSON"
    actor = doc.get("actor") if isinstance(doc.get("actor"), dict) else {}
    agrees = (
        doc.get("workspace_id") == str(ws)
        and doc.get("seq") == seq
        and doc.get("event_id") == str(row["event_id"])
        and doc.get("event_type") == row["event_type"]
        and isinstance(actor, dict)
        and actor.get("subject") == row["actor_subject"]
        and doc.get("subject_ids") == list(row["subject_ids"])
    )
    if not agrees:
        return "row columns disagree with the hashed body"
    return None
