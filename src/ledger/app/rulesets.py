"""Rule sets: versioned matching policy, registered per workspace (immutable), one active."""

from __future__ import annotations

from ledger.app.authz import Permission, require
from ledger.app.container import AppContainer
from ledger.config.ruleset import parse_ruleset
from ledger.contracts.store import RulesetRecord
from ledger.domain import Actor
from ledger.errors import InputError, NotFound, RulesetError

MAX_RULESET_BYTES = 512 * 1024


def register_ruleset(
    c: AppContainer, actor: Actor, workspace_id: str, *, source_text: str, activate: bool
) -> RulesetRecord:
    """Validate and store a rule set; optionally make it the active one in the same
    transaction. Registration is idempotent on the content hash."""
    require(actor, Permission.MANAGE_RULESETS)
    if len(source_text.encode("utf-8")) > MAX_RULESET_BYTES:
        raise InputError(f"rule set exceeds {MAX_RULESET_BYTES} bytes")
    # Parse before opening a transaction: a caller's invalid TOML is an input error (422) with
    # the offending key path, not a configuration error of this deployment.
    try:
        parse_ruleset(source_text, source="request")
    except RulesetError as exc:
        raise InputError(f"invalid rule set: {exc.message}", details=dict(exc.details)) from exc
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        record = uow.rulesets.register(source_text)
        if activate:
            uow.rulesets.activate(record.ruleset_id)
    return record


def activate_ruleset(
    c: AppContainer, actor: Actor, workspace_id: str, *, ruleset_id: str
) -> RulesetRecord:
    require(actor, Permission.MANAGE_RULESETS)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        record = uow.rulesets.get(ruleset_id)
        if record is None:
            raise NotFound(f"rule set {ruleset_id} is not registered in this workspace")
        uow.rulesets.activate(ruleset_id)
    return record


def active_ruleset(c: AppContainer, actor: Actor, workspace_id: str) -> RulesetRecord:
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        record = uow.rulesets.active()
    if record is None:
        raise NotFound("this workspace has no active rule set")
    return record


def get_ruleset(c: AppContainer, actor: Actor, workspace_id: str, ruleset_id: str) -> RulesetRecord:
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        record = uow.rulesets.get(ruleset_id)
    if record is None:
        raise NotFound(f"rule set {ruleset_id} is not registered in this workspace")
    return record
