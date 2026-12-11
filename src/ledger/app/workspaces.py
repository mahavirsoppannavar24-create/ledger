"""Workspaces: separate books (entities) within one deployment."""

from __future__ import annotations

from collections.abc import Sequence

from ledger.app.authz import Permission, require
from ledger.app.container import AppContainer
from ledger.contracts.store import WorkspaceRecord
from ledger.domain import Actor
from ledger.errors import InputError

MAX_NAME_LENGTH = 200


def create_workspace(c: AppContainer, actor: Actor, *, name: str) -> WorkspaceRecord:
    """Create a workspace. When a default rule set is configured it is registered and activated
    in the new workspace in a second transaction (both steps are audited by the store)."""
    require(actor, Permission.MANAGE_WORKSPACES)
    clean = name.strip()
    if not clean or len(clean) > MAX_NAME_LENGTH:
        raise InputError(f"workspace name must be 1..{MAX_NAME_LENGTH} characters")
    store = c.require_store()
    workspace = store.create_workspace(clean, actor)
    if c.default_ruleset_source is not None:
        with store.unit_of_work(workspace.workspace_id, actor) as uow:
            record = uow.rulesets.register(c.default_ruleset_source)
            uow.rulesets.activate(record.ruleset_id)
    return workspace


def list_workspaces(c: AppContainer, actor: Actor) -> Sequence[WorkspaceRecord]:
    """Single organisation per deployment: every role holder sees every workspace."""
    require(actor, Permission.READ)
    return c.require_store().list_workspaces()
