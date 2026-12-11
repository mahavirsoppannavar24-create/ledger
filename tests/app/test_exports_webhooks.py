"""Export rules, webhook routing and unavailable capabilities."""

from __future__ import annotations

import csv
import io
import json

import pytest

from app.fakes import FakePlaidGateway, FakeQboGateway
from app.support import (
    ADMIN,
    APPROVER_A,
    POSTER,
    PREPARER,
    UNAVAILABLE,
    VIEWER,
    container,
    make_world,
    settings,
)
from ledger.app import audit, connections, documents, exports, review, webhooks
from ledger.config.settings import QboSettings, Secret
from ledger.contracts.store import (
    AccountMapping,
    ConnectionStatus,
    EventType,
    ExportKind,
    JobKind,
    ProposalState,
    Provider,
)
from ledger.domain import Adjustment, AdjustmentKind, SourceSystem
from ledger.errors import (
    ConflictError,
    InputError,
    IntegrationUnavailable,
    PermissionDenied,
    WebhookVerificationError,
)
from ledger.money import Money


def _approved(w, **seed):  # type: ignore[no-untyped-def]
    t, i = w.seed_sources(**seed)
    record = w.add_proposal(t, [i])
    review.approve(w.c, APPROVER_A, w.workspace_id, record.proposal_uuid)
    return t, i, record


def _qbo_settings(*, writeback: bool) -> QboSettings:
    return QboSettings(
        client_id="test-client",
        client_secret=Secret("test-secret"),
        redirect_uri="https://ledger.test/api/v1/connections/qbo/callback",
        environment="sandbox",
        writeback_enabled=writeback,
    )


# -- exports ----------------------------------------------------------------------------------


def test_file_export_is_poster_only_and_deterministic() -> None:
    w = make_world()
    _, _, record = _approved(w)
    with pytest.raises(PermissionDenied):
        exports.create_export(
            w.c,
            APPROVER_A,
            w.workspace_id,
            kind=ExportKind.FILE,
            proposal_uuids=[record.proposal_uuid],
        )
    export = exports.create_export(
        w.c, POSTER, w.workspace_id, kind=ExportKind.FILE, proposal_uuids=[record.proposal_uuid]
    )
    assert (
        w.store.ws(w.workspace_id).proposals[record.proposal_uuid].state is ProposalState.EXPORTED
    )
    assert w.store.jobs(JobKind.POST_EXPORT) == []

    first = exports.export_package(w.c, VIEWER, w.workspace_id, export.export_id)
    second = exports.export_package(w.c, VIEWER, w.workspace_id, export.export_id)
    assert first == second
    rows = list(csv.DictReader(io.StringIO(first.csv.decode("utf-8"))))
    assert len(rows) == 1
    assert rows[0]["proposal_uuid"] == record.proposal_uuid
    assert rows[0]["amount"] == "1000.00"
    assert json.loads(first.json)["format"] == "ledger-export/1"


def test_only_approved_proposals_export() -> None:
    w = make_world()
    t, i = w.seed_sources()
    record = w.add_proposal(t, [i])
    with pytest.raises(ConflictError):
        exports.create_export(
            w.c, POSTER, w.workspace_id, kind=ExportKind.FILE, proposal_uuids=[record.proposal_uuid]
        )
    with pytest.raises(InputError):
        exports.create_export(w.c, POSTER, w.workspace_id, kind=ExportKind.FILE, proposal_uuids=[])


def test_qbo_export_needs_writeback_enabled() -> None:
    w = make_world(qbo=FakeQboGateway())
    _, _, record = _approved(w)
    with pytest.raises(IntegrationUnavailable) as err:
        exports.create_export(
            w.c,
            POSTER,
            w.workspace_id,
            kind=ExportKind.QBO_API,
            proposal_uuids=[record.proposal_uuid],
        )
    assert err.value.capability == "qbo_writeback"


def _writeback_world():  # type: ignore[no-untyped-def]
    return make_world(qbo=FakeQboGateway(), settings=settings(qbo=_qbo_settings(writeback=True)))


def test_qbo_export_rejects_adjustments_and_unmapped_accounts() -> None:
    w = _writeback_world()
    t, i = w.seed_sources(source_system=SourceSystem.QBO, scope="realm-1")
    fee = Adjustment(
        AdjustmentKind.BANK_FEE, f"{w.ruleset_id}/wire-fee-in", Money(1500, "USD"), "fee"
    )
    with_fee = w.add_proposal(t, [i], adjustments=(fee,), state=ProposalState.APPROVED)
    with pytest.raises(InputError) as err:
        exports.create_export(
            w.c,
            POSTER,
            w.workspace_id,
            kind=ExportKind.QBO_API,
            proposal_uuids=[with_fee.proposal_uuid],
        )
    assert err.value.details["reason"] == "has_adjustments"

    plain = w.add_proposal(t, [i], state=ProposalState.APPROVED)
    with pytest.raises(ConflictError) as conflict:
        exports.create_export(
            w.c,
            POSTER,
            w.workspace_id,
            kind=ExportKind.QBO_API,
            proposal_uuids=[plain.proposal_uuid],
        )
    assert conflict.value.details["reason"] == "account_not_mapped"


def test_qbo_export_queues_one_idempotent_posting_job_per_proposal() -> None:
    w = _writeback_world()
    t, i = w.seed_sources(source_system=SourceSystem.QBO, scope="realm-1")
    record = w.add_proposal(t, [i], state=ProposalState.APPROVED)
    ws = w.store.ws(w.workspace_id)
    with w.store.unit_of_work(w.workspace_id, ADMIN) as uow:
        conn = uow.connections.create(Provider.QBO, "realm-1", "Books")
        uow.connections.map_account(
            AccountMapping(t.account_id, conn.connection_id, "35", "Checking")
        )
    export = exports.create_export(
        w.c, POSTER, w.workspace_id, kind=ExportKind.QBO_API, proposal_uuids=[record.proposal_uuid]
    )
    jobs = w.store.jobs(JobKind.POST_EXPORT)
    assert len(jobs) == 1
    assert jobs[0].dedupe_key == f"post:{export.items[0].idempotency_key}"
    assert ws.proposals[record.proposal_uuid].state is ProposalState.EXPORTED


def test_item_from_another_company_cannot_be_written_back() -> None:
    w = _writeback_world()
    t, i = w.seed_sources(source_system=SourceSystem.QBO, scope="realm-other")
    record = w.add_proposal(t, [i], state=ProposalState.APPROVED)
    with w.store.unit_of_work(w.workspace_id, ADMIN) as uow:
        conn = uow.connections.create(Provider.QBO, "realm-1", "Books")
        uow.connections.map_account(
            AccountMapping(t.account_id, conn.connection_id, "35", "Checking")
        )
    with pytest.raises(InputError) as err:
        exports.create_export(
            w.c,
            POSTER,
            w.workspace_id,
            kind=ExportKind.QBO_API,
            proposal_uuids=[record.proposal_uuid],
        )
    assert err.value.details["reason"] == "item_not_from_company"


def test_mark_posted_is_poster_only() -> None:
    w = make_world()
    _, _, record = _approved(w)
    with pytest.raises(PermissionDenied):
        exports.mark_posted(w.c, PREPARER, w.workspace_id, record.proposal_uuid, note=None)
    posted = exports.mark_posted(w.c, POSTER, w.workspace_id, record.proposal_uuid, note="entered")
    assert posted.state is ProposalState.POSTED
    with pytest.raises(ConflictError):
        exports.mark_posted(w.c, POSTER, w.workspace_id, record.proposal_uuid, note=None)


# -- webhooks ---------------------------------------------------------------------------------


def _plaid_world():  # type: ignore[no-untyped-def]
    w = make_world(plaid=FakePlaidGateway())
    with w.store.unit_of_work(w.workspace_id, ADMIN) as uow:
        conn = uow.connections.create(Provider.PLAID, "item-123", "Bank")
    return w, conn


def _plaid_body(code: str, webhook_type: str = "TRANSACTIONS", **extra: object) -> bytes:
    return json.dumps(
        {"webhook_type": webhook_type, "webhook_code": code, "item_id": "item-123", **extra}
    ).encode()


def test_plaid_webhook_signature_is_verified_before_anything_else() -> None:
    w, _ = _plaid_world()
    events_before = len(w.store.ws(w.workspace_id).events)
    with pytest.raises(WebhookVerificationError):
        webhooks.handle_plaid_webhook(
            w.c, body=_plaid_body("SYNC_UPDATES_AVAILABLE"), verification_header=None
        )
    with pytest.raises(WebhookVerificationError):
        webhooks.handle_plaid_webhook(
            w.c, body=_plaid_body("SYNC_UPDATES_AVAILABLE"), verification_header="forged"
        )
    assert len(w.store.ws(w.workspace_id).events) == events_before
    assert w.store.jobs() == []


def test_plaid_sync_webhook_routes_to_its_connection_and_dedupes() -> None:
    w, conn = _plaid_world()
    header = "valid-plaid-signature"
    first = webhooks.handle_plaid_webhook(
        w.c, body=_plaid_body("SYNC_UPDATES_AVAILABLE"), verification_header=header
    )
    second = webhooks.handle_plaid_webhook(
        w.c, body=_plaid_body("SYNC_UPDATES_AVAILABLE"), verification_header=header
    )
    assert first.routed_connections == (conn.connection_id,)
    assert first.jobs == second.jobs
    assert len(w.store.jobs(JobKind.SYNC_PLAID)) == 1
    received = [
        e
        for e in w.store.ws(w.workspace_id).events
        if e.event_type == EventType.WEBHOOK_RECEIVED.value
    ]
    assert len(received) == 2


def test_plaid_login_required_and_repair_change_connection_status() -> None:
    w, conn = _plaid_world()
    header = "valid-plaid-signature"
    webhooks.handle_plaid_webhook(
        w.c,
        body=_plaid_body("ERROR", "ITEM", error={"error_code": "ITEM_LOGIN_REQUIRED"}),
        verification_header=header,
    )
    ws = w.store.ws(w.workspace_id)
    assert ws.connections[conn.connection_id].status is ConnectionStatus.REAUTHORIZATION_REQUIRED
    reason = ws.connections[conn.connection_id].status_reason
    assert reason is not None and "update mode" in reason and "not by linking" in reason
    assert w.store.jobs() == []
    outcome = webhooks.handle_plaid_webhook(
        w.c, body=_plaid_body("LOGIN_REPAIRED", "ITEM"), verification_header=header
    )
    assert ws.connections[conn.connection_id].status is ConnectionStatus.ACTIVE
    assert len(outcome.jobs) == 1


def test_plaid_pending_expiration_warns_without_stopping_syncs() -> None:
    w, conn = _plaid_world()
    header = "valid-plaid-signature"
    webhooks.handle_plaid_webhook(
        w.c,
        body=_plaid_body(
            "PENDING_EXPIRATION", "ITEM", consent_expiration_time="2027-01-15T13:25:17Z"
        ),
        verification_header=header,
    )
    record = w.store.ws(w.workspace_id).connections[conn.connection_id]
    assert record.status is ConnectionStatus.ACTIVE
    assert record.status_reason is not None
    assert "PENDING_EXPIRATION" in record.status_reason and "update mode" in record.status_reason
    assert "2027-01-15T13:25:17Z" in record.status_reason
    outcome = webhooks.handle_plaid_webhook(
        w.c, body=_plaid_body("SYNC_UPDATES_AVAILABLE"), verification_header=header
    )
    assert len(outcome.jobs) == 1


def test_plaid_webhook_for_unknown_item_is_ignored() -> None:
    w, _ = _plaid_world()
    body = json.dumps(
        {
            "webhook_type": "TRANSACTIONS",
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "item_id": "nope",
        }
    ).encode()
    outcome = webhooks.handle_plaid_webhook(
        w.c, body=body, verification_header="valid-plaid-signature"
    )
    assert outcome.routed_connections == ()
    assert outcome.ignored == ("unknown item",)


def test_qbo_webhook_routes_by_realm_and_ignores_unknown_realms() -> None:
    w = make_world(qbo=FakeQboGateway())
    with w.store.unit_of_work(w.workspace_id, ADMIN) as uow:
        conn = uow.connections.create(Provider.QBO, "realm-1", "Books")
    body = json.dumps(
        {
            "events": [
                {"realm_id": "realm-1", "entity": "Invoice", "id": "12", "operation": "Update"},
                {"realm_id": "realm-9", "entity": "Invoice", "id": "1", "operation": "Create"},
            ]
        }
    ).encode()
    with pytest.raises(WebhookVerificationError):
        webhooks.handle_qbo_webhook(w.c, body=body, signature_header="bad")
    outcome = webhooks.handle_qbo_webhook(w.c, body=body, signature_header="valid-qbo-signature")
    assert outcome.routed_connections == (conn.connection_id,)
    assert outcome.ignored == ("unknown realm",)
    assert len(w.store.jobs(JobKind.SYNC_QBO)) == 1


# -- unavailable capabilities -----------------------------------------------------------------


def test_unconfigured_integrations_report_unavailable_never_fall_back() -> None:
    w = make_world()
    with pytest.raises(IntegrationUnavailable) as plaid:
        connections.plaid_link_token(w.c, ADMIN, w.workspace_id)
    assert plaid.value.capability == "plaid"
    with pytest.raises(IntegrationUnavailable):
        connections.qbo_start(w.c, ADMIN, w.workspace_id)
    with pytest.raises(IntegrationUnavailable):
        webhooks.handle_plaid_webhook(w.c, body=b"{}", verification_header="x")
    with pytest.raises(IntegrationUnavailable):
        documents.interpret_remittance(w.c, PREPARER, w.workspace_id, txn_id="t", text="INV-1")
    caps = {c.name: c for c in audit.capabilities(w.c, VIEWER)}
    assert not caps["plaid"].available and caps["plaid"].reason
    assert caps["database"].available


def test_document_upload_reports_extraction_unavailable() -> None:
    w = make_world()
    _, i = w.seed_sources()
    upload = documents.upload_document(
        w.c,
        PREPARER,
        w.workspace_id,
        filename="inv.pdf",
        media_type="application/pdf",
        content=b"%PDF-1.7 test",
        item_id=i.item_id,
    )
    assert upload.extraction.status == "unavailable"
    assert upload.extraction.reason == UNAVAILABLE.reason
    assert w.store.jobs() == []


def test_without_database_every_use_case_is_unavailable() -> None:
    w = make_world()
    c = container(UNAVAILABLE, w.clock)
    with pytest.raises(IntegrationUnavailable) as err:
        review.get_proposal(c, VIEWER, w.workspace_id, "p")
    assert err.value.capability == "database"
