"""Review interface through ``TestClient``: every page renders, every form drives the application
layer, and approvals, segregation of duties and four-eyes rules hold through the forms."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from dataclasses import replace

import pytest

from app.support import ADMIN
from ledger.contracts.store import (
    ExceptionRecord,
    ExceptionState,
    ProposalRecord,
    ProposalState,
    Provider,
    SourceRejection,
)
from ledger.domain import (
    BankTransaction,
    ExceptionCase,
    ExceptionKind,
    Explanation,
    OpenItem,
    ScoreTerm,
)
from ledger.service.ui.format import MINUS
from service.oidc_support import SigningKey, rsa_key
from testkit.builders import REPO_ROOT
from ui.support import UiClient, make_ui, text_of

DATA = REPO_ROOT / "examples" / "data"


@pytest.fixture(scope="module")
def signing() -> SigningKey:
    return rsa_key("ui-key")


@pytest.fixture
def ui(signing: SigningKey) -> Iterator[UiClient]:
    u = make_ui(signing)
    with u.client:
        yield u


def _proposal(
    ui: UiClient, amount: str = "1000.00", headline: str = "Receipt settles INV-1001"
) -> tuple[ProposalRecord, BankTransaction, OpenItem]:
    t, i = ui.world.seed_sources(amount=amount)
    record = ui.world.add_proposal(t, [i])
    explanation = Explanation(
        headline=headline,
        terms=(
            ScoreTerm("prior", "prior", -6629, "prior match probability 0.01"),
            ScoreTerm("reference", "doc_number_exact", 10103, "reference INV-1001", i.item_id),
        ),
        score_millibits=3474,
        margin_millibits=3474,
    )
    stored = replace(record, proposal=replace(record.proposal, explanation=explanation))
    ui.world.store.ws(ui.world.workspace_id).proposals[record.proposal_uuid] = stored
    return stored, t, i


def _state(ui: UiClient, proposal_uuid: str) -> ProposalState:
    return ui.world.store.ws(ui.world.workspace_id).proposals[proposal_uuid].state


# -- pages ------------------------------------------------------------------------------------


def test_every_page_renders_without_scripts_for_a_viewer(ui: UiClient) -> None:
    record, _, _ = _proposal(ui)
    run_id = record.run_id
    pages = [
        "/ui/",
        f"{ui.ws}/proposals",
        f"{ui.ws}/proposals/{record.proposal_uuid}",
        f"{ui.ws}/exceptions",
        f"{ui.ws}/runs",
        f"{ui.ws}/runs/{run_id}",
        f"{ui.ws}/imports",
        f"{ui.ws}/exports",
        f"{ui.ws}/connections",
        f"{ui.ws}/audit",
        f"{ui.ws}/audit?verify=true",
    ]
    for path in pages:
        response = ui.get("viewer", path)
        assert response.status_code == 200, (path, response.text)
        assert response.headers["content-type"].startswith("text/html")
        assert "<script" not in response.text.lower()
        assert 'href="/ui/static/ledger.css"' in response.text
    # A viewer sees no decision or change forms.
    detail = ui.get("viewer", f"{ui.ws}/proposals/{record.proposal_uuid}").text
    assert "/approve" not in detail and "/reject" not in detail


def test_workspace_root_redirects_to_the_queue(ui: UiClient) -> None:
    response = ui.get("viewer", ui.ws, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == f"{ui.ws}/proposals"


def test_proposal_detail_shows_identity_terms_margin_and_approval_state(ui: UiClient) -> None:
    record, _, i = _proposal(ui, amount="12500.00")
    page = ui.get("approver-a", f"{ui.ws}/proposals/{record.proposal_uuid}")
    text = text_of(page)
    assert "Receipt settles INV-1001" in text
    assert "Allocated to items 12500.00 USD" in text
    assert "Bank amount 12500.00 USD" in text
    assert "The allocations balance the bank amount." in text
    assert "doc_number_exact" in text and "+10.103" in text and MINUS + "6.629" in text
    assert "Margin over the next explanation +3.474 bits" in text
    assert "Approvals required 2 (four-eyes rule of the rule set)" in text
    assert "Approvals recorded 0 of 2" in text
    assert f'action="{ui.ws}/proposals/{record.proposal_uuid}/approve"' in page.text
    assert i.item_id in page.text


def test_text_from_records_is_escaped(ui: UiClient) -> None:
    record, _, _ = _proposal(ui, headline='<img src=x onerror="alert(1)">')
    page = ui.get("viewer", f"{ui.ws}/proposals/{record.proposal_uuid}").text
    assert "<img src=x" not in page
    assert "&lt;img src=x onerror=&#34;alert(1)&#34;&gt;" in page


def test_proposal_queue_filters_by_state_and_score(ui: UiClient) -> None:
    record, _, _ = _proposal(ui)
    open_page = ui.get("viewer", f"{ui.ws}/proposals")
    assert record.proposal_uuid in open_page.text
    high = ui.get("viewer", f"{ui.ws}/proposals?min_score_bits=20")
    assert record.proposal_uuid not in high.text
    rejected_only = ui.get("viewer", f"{ui.ws}/proposals?state=rejected")
    assert record.proposal_uuid not in rejected_only.text
    bad = ui.get("viewer", f"{ui.ws}/proposals?state=bogus")
    assert bad.status_code == 422


# -- approvals through forms ------------------------------------------------------------------


def test_four_eyes_approval_needs_two_different_approvers(ui: UiClient) -> None:
    record, _, _ = _proposal(ui, amount="12500.00")
    url = f"{ui.ws}/proposals/{record.proposal_uuid}"
    first = ui.post("approver-a", f"{url}/approve", {"reason": "checked remittance"})
    assert first.status_code == 303
    assert first.headers["location"] == f"{url}?done=partially_approved"
    assert _state(ui, record.proposal_uuid) is ProposalState.PARTIALLY_APPROVED
    page = text_of(ui.get("approver-a", first.headers["location"]))
    assert "First approval recorded. A second approver must approve it." in page
    assert "Approvals recorded 1 of 2" in page
    assert "You recorded the first approval." in page

    again = ui.post("approver-a", f"{url}/approve", {})
    assert again.status_code in (403, 409)
    assert "<h1>The request was not completed</h1>" in again.text
    assert _state(ui, record.proposal_uuid) is ProposalState.PARTIALLY_APPROVED

    second = ui.post("approver-b", f"{url}/approve", {})
    assert second.headers["location"] == f"{url}?done=approved"
    assert _state(ui, record.proposal_uuid) is ProposalState.APPROVED
    assert "Approvals recorded 2 of 2" in text_of(ui.get("viewer", url))


def test_roles_are_enforced_by_the_application_layer(ui: UiClient) -> None:
    record, _, _ = _proposal(ui)
    url = f"{ui.ws}/proposals/{record.proposal_uuid}"
    for who in ("viewer", "poster", "preparer"):
        response = ui.post(who, f"{url}/approve", {})
        assert response.status_code == 403, who
        assert "approve requires one of the roles" in response.text
    assert _state(ui, record.proposal_uuid) is ProposalState.OPEN


def test_reject_requires_a_reason(ui: UiClient) -> None:
    record, _, _ = _proposal(ui)
    url = f"{ui.ws}/proposals/{record.proposal_uuid}"
    missing = ui.post("approver-a", f"{url}/reject", {})
    assert missing.status_code == 422
    assert "reason" in text_of(missing)
    done = ui.post("approver-a", f"{url}/reject", {"reason": "customer disputes the invoice"})
    assert done.headers["location"] == f"{url}?done=rejected"
    assert _state(ui, record.proposal_uuid) is ProposalState.REJECTED


# -- manual match -----------------------------------------------------------------------------


def _builder(txn_id: str, item_id: str, amount: str) -> dict[str, list[str] | str]:
    return {
        "txn_id": txn_id,
        "item_id": [item_id, ""],
        "amount": [amount, ""],
        "adj_rule": [""],
        "adj_amount": [""],
        "adj_item": [""],
        "note": "matched from remittance email",
        "exception_uuid": "",
    }


def test_manual_match_is_checked_on_the_server_before_it_can_be_created(ui: UiClient) -> None:
    t, i = ui.world.seed_sources(amount="1000.00")
    form = f"{ui.ws}/manual-match"
    assert ui.get("preparer", f"{form}?txn_id={t.txn_id}").status_code == 200

    short = ui.post("preparer", f"{form}/check", _builder(t.txn_id, i.item_id, "900.00"))
    assert short.status_code == 422
    text = text_of(short)
    assert "The match does not balance" in text and MINUS + "100.00 USD" in text
    assert "Create manual match" not in text

    over = ui.post("preparer", f"{form}/check", _builder(t.txn_id, i.item_id, "1100.00"))
    assert "exceeds the item's effective open balance" in text_of(over)

    ok = ui.post("preparer", f"{form}/check", _builder(t.txn_id, i.item_id, "1,000.00"))
    assert ok.status_code == 200
    assert "The match balances." in text_of(ok)
    assert f'formaction="{form}"' in ok.text

    # Submitting an unbalanced match directly is refused by the same check.
    forged = ui.post("preparer", form, _builder(t.txn_id, i.item_id, "900.00"))
    assert forged.status_code == 422
    created = ui.post("preparer", form, _builder(t.txn_id, i.item_id, "1000.00"))
    assert created.status_code == 303
    location = created.headers["location"]
    assert location.endswith("?done=manual_created")
    proposal_uuid = location.split("/proposals/")[1].split("?")[0]
    stored = ui.world.store.ws(ui.world.workspace_id).proposals[proposal_uuid]
    assert stored.manual and stored.state is ProposalState.OPEN
    # It enters review like an engine proposal: an approver decides it.
    assert (
        ui.post("approver-a", f"{ui.ws}/proposals/{proposal_uuid}/approve", {}).status_code == 303
    )


def test_manual_match_needs_the_manual_match_permission(ui: UiClient) -> None:
    t, i = ui.world.seed_sources(amount="1000.00")
    response = ui.post(
        "approver-a", f"{ui.ws}/manual-match/check", _builder(t.txn_id, i.item_id, "1000.00")
    )
    assert response.status_code == 403


# -- exceptions -------------------------------------------------------------------------------


def test_exception_queue_detail_and_resolution(ui: UiClient) -> None:
    t, i = ui.world.seed_sources(amount="1000.00")
    case = ExceptionCase(
        exception_id="exc-ui",
        kind=ExceptionKind.AMBIGUOUS_MATCH,
        txn_ids=(t.txn_id,),
        item_ids=(i.item_id,),
        explanation=Explanation(headline="two rent charges fit this payment", terms=()),
    )
    key = str(uuid.uuid4())
    ws = ui.world.store.ws(ui.world.workspace_id)
    ws.exceptions[key] = ExceptionRecord(
        key, "run", case, ExceptionState.OPEN, ui.world.clock.now()
    )
    queue = ui.get("viewer", f"{ui.ws}/exceptions")
    assert "two rent charges fit this payment" in queue.text
    detail = ui.get("preparer", f"{ui.ws}/exceptions/{key}")
    assert f"manual-match?exception_uuid={key}" in detail.text
    builder = ui.get("preparer", f"{ui.ws}/manual-match?exception_uuid={key}")
    assert f'value="{t.txn_id}"' in builder.text and f'value="{i.item_id}"' in builder.text

    resolved = ui.post(
        "preparer",
        f"{ui.ws}/exceptions/{key}/resolve",
        {"resolution": "not_a_match", "note": "owner transfer"},
    )
    assert resolved.status_code == 303
    assert ws.exceptions[key].state is ExceptionState.RESOLVED
    assert "Resolved" in text_of(ui.get("viewer", resolved.headers["location"]))


# -- imports, runs, exports, audit ------------------------------------------------------------


def test_imports_upload_statement_and_items(ui: UiClient) -> None:
    statement = (DATA / "statement-deposits.csv").read_bytes()
    response = ui.post(
        "preparer",
        f"{ui.ws}/imports/statement",
        {"profile": "bank-signed-us"},
        files={"file": ("statement-deposits.csv", statement, "text/csv")},
    )
    assert response.status_code == 200, response.text
    assert "Statement imported" in text_of(response) and "5 transactions" in text_of(response)
    items = (DATA / "ar-invoices.csv").read_bytes()
    response = ui.post(
        "preparer",
        f"{ui.ws}/imports/items",
        {"profile": "items-ar-invoices"},
        files={"file": ("ar-invoices.csv", items, "text/csv")},
    )
    assert response.status_code == 200, response.text
    assert "Items: 14 new" in text_of(response)
    refused = ui.post(
        "viewer",
        f"{ui.ws}/imports/items",
        {"profile": "items-ar-invoices"},
        files={"file": ("ar-invoices.csv", items, "text/csv")},
    )
    assert refused.status_code == 403


def test_request_run_and_view_it(ui: UiClient) -> None:
    response = ui.post("preparer", f"{ui.ws}/runs", {"as_of": "2026-03-02", "mode": "full"})
    assert response.status_code == 303
    run_page = ui.get("viewer", response.headers["location"])
    assert run_page.status_code == 200
    assert "Run requested." in text_of(run_page) and "Queued" in text_of(run_page)
    bad = ui.post("preparer", f"{ui.ws}/runs", {"as_of": "03/02/2026"})
    assert bad.status_code == 422


def test_export_download_and_mark_posted(ui: UiClient) -> None:
    t, i = ui.world.seed_sources(amount="1000.00")
    record = ui.world.add_proposal(t, [i], state=ProposalState.APPROVED)
    page = ui.get("poster", f"{ui.ws}/exports")
    assert record.proposal_uuid in page.text
    created = ui.post(
        "poster", f"{ui.ws}/exports", {"kind": "file", "proposal_uuid": [record.proposal_uuid]}
    )
    assert created.status_code == 303, created.text
    export_url = created.headers["location"].split("?")[0]
    export_page = ui.get("poster", created.headers["location"])
    assert "Download CSV" in export_page.text
    csv = ui.get("poster", f"{export_url}/package.csv")
    assert csv.status_code == 200
    assert csv.headers["content-disposition"].startswith("attachment;")
    assert ui.get("poster", f"{export_url}/package.csv").content == csv.content
    assert ui.get("poster", f"{export_url}/package.json").status_code == 200
    assert _state(ui, record.proposal_uuid) is ProposalState.EXPORTED
    # The listing reads export.created events; their body format is the store's (covered by
    # the end-to-end service test on PostgreSQL). Here: one row, by the poster.
    listed = text_of(ui.get("viewer", f"{ui.ws}/exports"))
    assert "user:poster" in listed and "No export has been created yet." not in listed

    posted = ui.post(
        "poster", f"{ui.ws}/proposals/{record.proposal_uuid}/mark-posted", {"note": "imported"}
    )
    assert posted.status_code == 303
    assert _state(ui, record.proposal_uuid) is ProposalState.POSTED
    assert (
        ui.post("viewer", f"{ui.ws}/exports", {"proposal_uuid": [record.proposal_uuid]}).status_code
        == 403
    )


def test_connections_capabilities_and_audit_verification(ui: UiClient) -> None:
    caps = text_of(ui.get("viewer", f"{ui.ws}/connections"))
    assert "plaid Unavailable" in caps
    audit = text_of(ui.get("viewer", f"{ui.ws}/audit?verify=true"))
    assert "The chain is intact." in audit
    assert re.search(r"\d+ events checked", audit)


def test_connection_lists_the_records_it_could_not_import(ui: UiClient) -> None:
    w = ui.world
    with w.store.unit_of_work(w.workspace_id, ADMIN) as uow:
        conn = uow.connections.create(Provider.PLAID, "item-ui", "First Bank")
        uow.connections.record_rejections(
            conn.connection_id,
            [
                SourceRejection(
                    "plaid-txn-7",
                    "unofficial_currency:XBT",
                    {"amount_text": "0.0001", "description": "<b>EXCHANGE</b>"},
                )
            ],
        )
    listing = ui.get("viewer", f"{ui.ws}/connections")
    assert f"{ui.ws}/connections/{conn.connection_id}/rejections" in listing.text
    page = ui.get("viewer", f"{ui.ws}/connections/{conn.connection_id}/rejections")
    assert page.status_code == 200
    body = text_of(page)
    assert "plaid-txn-7" in body and "unofficial_currency:XBT" in body
    assert "<b>EXCHANGE</b>" in body and "<b>EXCHANGE</b>" not in page.text  # escaped
    missing = ui.get("viewer", f"{ui.ws}/connections/{uuid.uuid4()}/rejections")
    assert missing.status_code == 404


def test_admin_creates_a_workspace(ui: UiClient) -> None:
    response = ui.post("admin", "/ui/workspaces", {"name": "Second entity"})
    assert response.status_code == 303
    assert response.headers["location"].endswith("/runs?done=workspace_created")
    assert "Second entity" in ui.get("viewer", "/ui/").text
    assert ui.post("preparer", "/ui/workspaces", {"name": "Not allowed"}).status_code == 403
