"""QuickBooks Online webhook verification and parsing.

``intuit-signature`` is base64(HMAC-SHA256(verifier token, raw body)). The digest is recomputed
over the exact bytes received and compared in constant time before the body is parsed.

Two payload formats are accepted and normalised to the same events:

* legacy: ``{"eventNotifications": [{"realmId", "dataChangeEvent": {"entities": [{"name", "id",
  "operation", "lastUpdated"}]}}]}``;
* CloudEvents (a JSON array): ``{"specversion", "id", "type": "qbo.<entity>.<event>.v1", "time",
  "intuitentityid", "intuitaccountid", "data"}``.

Entities are reported with QuickBooks' API names (``Invoice``, ``BillPayment``) and operations
with the legacy verbs (``Create``, ``Update``, ``Delete``, ``Merge``, ``Void``, ``Emailed``).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
from collections.abc import Mapping
from typing import Any, Final

from ledger.contracts.providers import QboWebhookEvent
from ledger.errors import WebhookVerificationError
from ledger.integrations.http import decode_json
from ledger.integrations.qbo.mapping import parse_server_time

_ENTITY_NAMES: Final[Mapping[str, str]] = {
    name.lower(): name
    for name in (
        "Account",
        "Bill",
        "BillPayment",
        "Budget",
        "Class",
        "CreditMemo",
        "Currency",
        "Customer",
        "Department",
        "Deposit",
        "Employee",
        "Estimate",
        "Invoice",
        "Item",
        "JournalCode",
        "JournalEntry",
        "Payment",
        "PaymentMethod",
        "Preferences",
        "Purchase",
        "PurchaseOrder",
        "RefundReceipt",
        "SalesReceipt",
        "TaxAgency",
        "Term",
        "TimeActivity",
        "Transfer",
        "Vendor",
        "VendorCredit",
    )
}

_OPERATIONS: Final[Mapping[str, str]] = {
    "created": "Create",
    "updated": "Update",
    "deleted": "Delete",
    "merged": "Merge",
    "voided": "Void",
    "emailed": "Emailed",
}


def verify_signature(body: bytes, signature_header: str | None, verifier_token: str) -> None:
    if not signature_header:
        raise WebhookVerificationError("missing intuit-signature header")
    try:
        received = base64.b64decode(signature_header.strip(), validate=True)
    except (binascii.Error, ValueError):
        raise WebhookVerificationError("intuit-signature is not base64") from None
    expected = hmac.new(verifier_token.encode("utf-8"), body, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, received):
        raise WebhookVerificationError("intuit-signature does not match the body")


def _entity_name(raw: str) -> str:
    return _ENTITY_NAMES.get(raw.lower(), raw[:1].upper() + raw[1:])


def _cloud_event(event: Mapping[str, Any]) -> QboWebhookEvent:
    kind = event.get("type")
    realm = event.get("intuitaccountid")
    entity_id = event.get("intuitentityid")
    if not (isinstance(kind, str) and isinstance(realm, str) and isinstance(entity_id, str)):
        raise WebhookVerificationError("CloudEvent lacks type / intuitaccountid / intuitentityid")
    parts = kind.split(".")
    if len(parts) < 3 or parts[0] != "qbo":
        raise WebhookVerificationError(f"unrecognised CloudEvent type {kind!r}")
    operation = _OPERATIONS.get(parts[2].lower(), parts[2][:1].upper() + parts[2][1:])
    return QboWebhookEvent(
        realm_id=realm,
        entity=_entity_name(parts[1]),
        entity_id=entity_id,
        operation=operation,
        occurred_at=parse_server_time(event.get("time")),
    )


def _legacy(payload: Mapping[str, Any]) -> list[QboWebhookEvent]:
    notifications = payload.get("eventNotifications")
    if not isinstance(notifications, list):
        raise WebhookVerificationError("eventNotifications is not a list")
    events: list[QboWebhookEvent] = []
    for notification in notifications:
        if not isinstance(notification, Mapping) or not isinstance(
            notification.get("realmId"), str
        ):
            raise WebhookVerificationError("event notification without realmId")
        change = notification.get("dataChangeEvent")
        entities = change.get("entities") if isinstance(change, Mapping) else None
        if not isinstance(entities, list):
            raise WebhookVerificationError("dataChangeEvent.entities is not a list")
        for entity in entities:
            if not (
                isinstance(entity, Mapping)
                and isinstance(entity.get("name"), str)
                and isinstance(entity.get("id"), str)
                and isinstance(entity.get("operation"), str)
            ):
                raise WebhookVerificationError("malformed dataChangeEvent entity")
            events.append(
                QboWebhookEvent(
                    realm_id=notification["realmId"],
                    entity=_entity_name(entity["name"]),
                    entity_id=entity["id"],
                    operation=entity["operation"],
                    occurred_at=parse_server_time(entity.get("lastUpdated")),
                )
            )
    return events


def parse_events(body: bytes) -> list[QboWebhookEvent]:
    try:
        payload = decode_json(body)
    except ValueError:
        raise WebhookVerificationError("webhook body is not JSON") from None
    if isinstance(payload, list):
        events = []
        for event in payload:
            if not isinstance(event, Mapping):
                raise WebhookVerificationError("CloudEvents array contains a non-object")
            events.append(_cloud_event(event))
        return events
    if isinstance(payload, Mapping) and "eventNotifications" in payload:
        return _legacy(payload)
    raise WebhookVerificationError("unrecognised QuickBooks webhook payload")
