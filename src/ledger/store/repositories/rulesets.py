"""Versioned, immutable rule sets per workspace, one of them active."""

from __future__ import annotations

from ledger.config.ruleset import Ruleset, parse_ruleset
from ledger.contracts.store import EventType, RulesetRecord
from ledger.errors import NotFound
from ledger.store.repositories._base import Row, StoreContext, utc


def _record(row: Row) -> RulesetRecord:
    return RulesetRecord(
        ruleset_id=row["ruleset_id"],
        name=row["name"],
        version=row["version"],
        content_hash=row["content_hash"],
        source_text=row["source_text"],
        registered_by=row["registered_by"],
        registered_at=utc(row["registered_at"]),
    )


class PostgresRulesetRepository:
    def __init__(self, ctx: StoreContext) -> None:
        self._ctx = ctx

    def register(self, source_text: str) -> RulesetRecord:
        """Idempotent on the parsed content hash: text that differs only in comments or layout
        resolves to the already registered record (and its original text)."""
        ctx = self._ctx
        ruleset = parse_ruleset(source_text, source="registered rule set")  # RulesetError surfaces
        ctx.lock_workspace()
        row = ctx.row(
            """INSERT INTO ledger.rulesets (workspace_id, ruleset_id, name, version, content_hash,
                   source_text, registered_by, registered_at)
               VALUES (%(ws)s, %(id)s, %(name)s, %(version)s, %(hash)s, %(text)s, %(actor)s,
                   %(now)s)
               ON CONFLICT (workspace_id, ruleset_id) DO NOTHING
               RETURNING *""",
            {
                "ws": ctx.ws,
                "id": ruleset.ruleset_id,
                "name": ruleset.meta.name,
                "version": ruleset.meta.version,
                "hash": ruleset.content_hash,
                "text": source_text,
                "actor": ctx.actor.subject,
                "now": ctx.now(),
            },
        )
        if row is None:
            existing = self.get(ruleset.ruleset_id)
            if existing is None:
                raise NotFound(f"rule set {ruleset.ruleset_id} not found")
            return existing
        ctx.emit(
            EventType.RULESET_REGISTERED,
            {
                "ruleset_id": ruleset.ruleset_id,
                "name": ruleset.meta.name,
                "version": ruleset.meta.version,
                "content_hash": ruleset.content_hash,
            },
            (ruleset.ruleset_id,),
        )
        return _record(row)

    def get(self, ruleset_id: str) -> RulesetRecord | None:
        row = self._ctx.row(
            "SELECT * FROM ledger.rulesets WHERE workspace_id = %(ws)s AND ruleset_id = %(id)s",
            {"ws": self._ctx.ws, "id": ruleset_id},
        )
        return None if row is None else _record(row)

    def parsed(self, ruleset_id: str) -> Ruleset:
        record = self.get(ruleset_id)
        if record is None:
            raise NotFound(f"rule set {ruleset_id!r} not found")
        return parse_ruleset(record.source_text, source=ruleset_id)

    def activate(self, ruleset_id: str) -> None:
        ctx = self._ctx
        ctx.lock_workspace()
        if self.get(ruleset_id) is None:
            raise NotFound(f"rule set {ruleset_id!r} not found")
        previous = ctx.row(
            "SELECT ruleset_id FROM ledger.workspace_rulesets WHERE workspace_id = %(ws)s "
            "FOR UPDATE",
            {"ws": ctx.ws},
        )
        if previous is not None and previous["ruleset_id"] == ruleset_id:
            return
        ctx.execute(
            """INSERT INTO ledger.workspace_rulesets (workspace_id, ruleset_id, activated_by,
                   activated_at)
               VALUES (%(ws)s, %(id)s, %(actor)s, %(now)s)
               ON CONFLICT (workspace_id) DO UPDATE
                 SET ruleset_id = EXCLUDED.ruleset_id, activated_by = EXCLUDED.activated_by,
                     activated_at = EXCLUDED.activated_at""",
            {"ws": ctx.ws, "id": ruleset_id, "actor": ctx.actor.subject, "now": ctx.now()},
        )
        ctx.emit(
            EventType.RULESET_ACTIVATED,
            {
                "ruleset_id": ruleset_id,
                "previous_ruleset_id": None if previous is None else previous["ruleset_id"],
            },
            (ruleset_id,),
        )

    def active(self) -> RulesetRecord | None:
        row = self._ctx.row(
            """SELECT r.* FROM ledger.workspace_rulesets w
                 JOIN ledger.rulesets r
                   ON r.workspace_id = w.workspace_id AND r.ruleset_id = w.ruleset_id
                WHERE w.workspace_id = %(ws)s""",
            {"ws": self._ctx.ws},
        )
        return None if row is None else _record(row)
