"""Audit log access: read events and re-verify the hash chain independently of the database."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from ledger.app.authz import Permission, require
from ledger.app.container import AppContainer
from ledger.config.settings import Capability
from ledger.contracts.store import ChainVerification, EventRecord
from ledger.domain import Actor
from ledger.errors import InputError

MAX_EVENTS_PAGE: Final = 1000


def list_events(
    c: AppContainer,
    actor: Actor,
    workspace_id: str,
    *,
    after_seq: int = 0,
    limit: int = 100,
    event_type: str | None = None,
    subject_id: str | None = None,
) -> Sequence[EventRecord]:
    require(actor, Permission.READ)
    if after_seq < 0 or not 1 <= limit <= MAX_EVENTS_PAGE:
        raise InputError(f"after_seq must be >= 0 and limit within 1..{MAX_EVENTS_PAGE}")
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        return list(
            uow.events.list(
                after_seq=after_seq, limit=limit, event_type=event_type, subject_id=subject_id
            )
        )


def verify_chain(c: AppContainer, actor: Actor, workspace_id: str) -> ChainVerification:
    """Recompute every link from the stored bodies. A broken chain is reported (``ok`` false,
    first bad sequence number), not raised: the caller is asking whether it is intact."""
    require(actor, Permission.READ)
    with c.require_store().unit_of_work(workspace_id, actor) as uow:
        return uow.events.verify()


def capabilities(c: AppContainer, actor: Actor) -> tuple[Capability, ...]:
    require(actor, Permission.READ)
    return c.capabilities()
