"""Provider webhooks: verify, then record, then enqueue.

The signature is verified by the gateway on the raw body before anything else happens: no
parsing for routing, no database access, no logging of the payload. After verification the
notification is routed to its connection (the one cross-workspace lookup), recorded as an
audit event and turned into a deduplicated sync job. Webhooks carry no data we trust beyond
"something changed": the sync job fetches the actual changes through the authenticated API.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from ledger.app.common import WEBHOOK_ACTOR
from ledger.app.connections import enqueue_sync, reauthorization_reason
from ledger.app.container import AppContainer
from ledger.contracts.providers import QboEntity, QboWebhookEvent
from ledger.contracts.store import (
    ConnectionRecord,
    ConnectionStatus,
    EventType,
    NewEvent,
    Provider,
)

log = logging.getLogger("ledger.app.webhooks")

MAX_RECORDED_ENTITIES: Final = 100
QBO_SYNC_ENTITIES: Final = frozenset(e.value for e in QboEntity if e is not QboEntity.ACCOUNT)


@dataclass(frozen=True, slots=True)
class WebhookOutcome:
    provider: str
    routed_connections: tuple[str, ...]
    jobs: tuple[str, ...]
    ignored: tuple[str, ...]  # reasons for notifications that were verified but not routed


def _find(c: AppContainer, provider: Provider, external_id: str) -> ConnectionRecord | None:
    with c.require_store().system_unit_of_work() as uow:
        return uow.connections.find_by_external(provider, external_id)


def _pending_reason(code: str, payload: Mapping[str, object]) -> str:
    when = payload.get("consent_expiration_time") or payload.get("disconnect_time")
    why = payload.get("reason")
    parts = [f"Plaid reported {code}"]
    if isinstance(why, str) and why:
        parts.append(f"({why[:60]})")
    if isinstance(when, str) and when:
        parts.append(f"for {when[:40]}")
    return (
        " ".join(parts)
        + ": access will stop unless the account holder renews it through Link in update mode"
    )


def handle_plaid_webhook(
    c: AppContainer, *, body: bytes, verification_header: str | None
) -> WebhookOutcome:
    plaid = c.require_plaid()
    hook = plaid.verify_webhook(body=body, verification_header=verification_header)
    connection = _find(c, Provider.PLAID, hook.item_id)
    if connection is None:
        log.warning(
            "plaid webhook for unknown item",
            extra={"webhook_type": hook.webhook_type, "webhook_code": hook.webhook_code},
        )
        return WebhookOutcome("plaid", (), (), ("unknown item",))
    error = hook.payload.get("error")
    error_code = error.get("error_code") if isinstance(error, dict) else None
    jobs: list[str] = []
    with c.require_store().unit_of_work(connection.workspace_id, WEBHOOK_ACTOR) as uow:
        uow.events.append(
            NewEvent(
                EventType.WEBHOOK_RECEIVED,
                {
                    "provider": Provider.PLAID.value,
                    "webhook_type": hook.webhook_type,
                    "webhook_code": hook.webhook_code,
                    "item_id": hook.item_id,
                    "environment": hook.environment,
                    "error_code": error_code if isinstance(error_code, str) else None,
                },
                subject_ids=(connection.connection_id,),
            )
        )
        key = (hook.webhook_type, hook.webhook_code)
        status = connection.status
        if key == ("ITEM", "ERROR") and error_code == "ITEM_LOGIN_REQUIRED":
            if status is ConnectionStatus.ACTIVE:
                uow.connections.set_status(
                    connection.connection_id,
                    ConnectionStatus.REAUTHORIZATION_REQUIRED,
                    reauthorization_reason(Provider.PLAID, "Plaid reported ITEM_LOGIN_REQUIRED"),
                )
        elif key == ("ITEM", "USER_PERMISSION_REVOKED"):
            if status is ConnectionStatus.ACTIVE:
                uow.connections.set_status(
                    connection.connection_id,
                    ConnectionStatus.REAUTHORIZATION_REQUIRED,
                    "the account holder revoked access at Plaid",
                )
        elif key == ("ITEM", "LOGIN_REPAIRED"):
            if status is ConnectionStatus.REAUTHORIZATION_REQUIRED:
                connection = uow.connections.set_status(
                    connection.connection_id, ConnectionStatus.ACTIVE, None
                )
            if connection.status is ConnectionStatus.ACTIVE:
                jobs.append(enqueue_sync(uow, connection, c.clock.now()).job_id)
        elif key in (("ITEM", "PENDING_EXPIRATION"), ("ITEM", "PENDING_DISCONNECT")):
            # The Item still works, so syncs continue; the warning stays on the connection until
            # an administrator renews consent through Link in update mode
            # (plaid_update_link_token / plaid_update_complete), which clears it.
            if status is ConnectionStatus.ACTIVE:
                uow.connections.set_status(
                    connection.connection_id,
                    ConnectionStatus.ACTIVE,
                    _pending_reason(hook.webhook_code, hook.payload),
                )
        elif (
            key == ("TRANSACTIONS", "SYNC_UPDATES_AVAILABLE") and status is ConnectionStatus.ACTIVE
        ):
            jobs.append(enqueue_sync(uow, connection, c.clock.now()).job_id)
        # Every other notification (NEW_ACCOUNTS_AVAILABLE, ...) is recorded for the operator
        # and needs no automatic action.
    return WebhookOutcome("plaid", (connection.connection_id,), tuple(jobs), ())


def handle_qbo_webhook(
    c: AppContainer, *, body: bytes, signature_header: str | None
) -> WebhookOutcome:
    qbo = c.require_qbo()
    events = qbo.verify_webhook(body=body, signature_header=signature_header)
    by_realm: dict[str, list[QboWebhookEvent]] = defaultdict(list)
    for event in events:
        by_realm[event.realm_id].append(event)
    routed: list[str] = []
    jobs: list[str] = []
    ignored: list[str] = []
    for realm_id in sorted(by_realm):
        realm_events = by_realm[realm_id]
        connection = _find(c, Provider.QBO, realm_id)
        if connection is None:
            ignored.append("unknown realm")
            continue
        routed.append(connection.connection_id)
        entities = sorted({(e.entity, e.entity_id, e.operation) for e in realm_events})
        with c.require_store().unit_of_work(connection.workspace_id, WEBHOOK_ACTOR) as uow:
            uow.events.append(
                NewEvent(
                    EventType.WEBHOOK_RECEIVED,
                    {
                        "provider": Provider.QBO.value,
                        "realm_id": realm_id,
                        "notifications": len(realm_events),
                        "entities": [
                            {"entity": ent, "id": ident, "operation": op}
                            for ent, ident, op in entities[:MAX_RECORDED_ENTITIES]
                        ],
                        "truncated": len(entities) > MAX_RECORDED_ENTITIES,
                    },
                    subject_ids=(connection.connection_id,),
                )
            )
            relevant = any(e.entity in QBO_SYNC_ENTITIES for e in realm_events)
            if relevant and connection.status is ConnectionStatus.ACTIVE:
                jobs.append(enqueue_sync(uow, connection, c.clock.now()).job_id)
    return WebhookOutcome("qbo", tuple(routed), tuple(jobs), tuple(ignored))
