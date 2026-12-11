"""The whole service on PostgreSQL: the real store, ``create_app`` with the review interface, a
local OpenID provider (generated keys, discovery and JWKS over ``httpx.MockTransport``), the
real statement parser and the example profiles and rule set.

Flow: an administrator creates a workspace; a preparer imports the example statements and open
items and requests a run; the worker processes the queue until idle; two approvers approve a
match above the four-eyes threshold and one approver a partial payment; a poster exports both
as a file, downloads it and marks them posted; the source balances are re-imported after
posting and the effective open balances neither double-count nor lose the payment; the audit
chain verifies through the interface and through ``ledger verify-chain``.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.support import settings
from cli.support import clear_ledger_env, run
from ledger.app import review
from ledger.app.container import AppContainer
from ledger.app.wiring import build_container
from ledger.app.worker import process_one
from ledger.config.settings import DatabaseSettings, HttpSettings, Secret
from ledger.contracts.store import ProposalFilter, ProposalRecord, ProposalState
from ledger.domain import Actor, Role
from ledger.service.app import create_app
from ledger.service.ui import build_ui_router
from service.oidc_support import FakeIdentityProvider, SigningKey, mint, oidc_settings, rsa_key
from store.kit import make_key
from testkit.builders import REPO_ROOT
from testkit.clock import FixedClock
from testkit.postgres import TestDatabase
from ui.support import ORIGIN, ROLES, text_of

pytestmark = pytest.mark.postgres

DATA = REPO_ROOT / "examples" / "data"
READER = Actor("user:e2e-reader", frozenset({Role.VIEWER}))


@dataclass
class Service:
    container: AppContainer
    client: TestClient
    signing: SigningKey
    clock: FixedClock
    db: TestDatabase

    def auth(self, who: str) -> dict[str, str]:
        token = mint(self.signing, now=self.clock.now(), subject=f"user:{who}", roles=ROLES[who])
        return {"Authorization": f"Bearer {token}"}

    def get(self, who: str, path: str) -> Any:
        return self.client.get(path, headers=self.auth(who))

    def post(self, who: str, path: str, data: Any = None, **kwargs: Any) -> Any:
        headers = {**self.auth(who), "Origin": ORIGIN}
        return self.client.post(path, data=data, headers=headers, follow_redirects=False, **kwargs)

    def upload(self, who: str, path: str, file: Path, profile: str | None) -> None:
        response = self.post(
            who,
            path,
            {"profile": profile or ""},
            files={"file": (file.name, file.read_bytes(), "application/octet-stream")},
        )
        assert response.status_code == 200, response.text


@pytest.fixture
def service(pg_database: TestDatabase) -> Iterator[Service]:
    signing = rsa_key("e2e-key")
    idp = FakeIdentityProvider([signing])
    clock = FixedClock(datetime(2026, 4, 1, 9, 0, tzinfo=UTC))
    config = settings(
        http=HttpSettings(public_origin=ORIGIN, max_upload_bytes=1 << 20),
        database=DatabaseSettings(
            url=Secret(pg_database.dsn),
            pool_min_size=1,
            pool_max_size=4,
            statement_timeout_ms=20_000,
        ),
        oidc=oidc_settings(),
        token_keys=(make_key("e2e"),),
        profile_dir=REPO_ROOT / "examples" / "profiles",
        ruleset_path=REPO_ROOT / "examples" / "rulesets" / "default.toml",
    )
    container = build_container(config, clock=clock, transport=idp.transport())
    app = create_app(container, extra_routers=[build_ui_router(container)])
    try:
        with TestClient(app, base_url=ORIGIN) as client:
            yield Service(container, client, signing, clock, pg_database)
    finally:
        store = container.require_store()
        close = getattr(store, "close", None)
        if callable(close):
            close()


def _find(records: list[ProposalRecord], fragment: str) -> ProposalRecord:
    matches = [r for r in records if fragment in r.proposal.explanation.headline]
    assert len(matches) == 1, [r.proposal.explanation.headline for r in records]
    return matches[0]


def _open_amount(s: Service, ws: str, item_id: str) -> int:
    with s.container.require_store().unit_of_work(ws, READER) as uow:
        current = uow.sources.get_item(item_id)
    assert current is not None
    return current.open_amount.minor


def test_import_run_approve_export_post_and_verify(
    service: Service, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = service
    # -- workspace, imports, run ------------------------------------------------------------
    created = s.post("admin", "/ui/workspaces", {"name": "Example Trading Co"})
    assert created.status_code == 303
    ws = created.headers["location"].split("/ui/w/")[1].split("/")[0]
    base = f"/ui/w/{ws}"

    s.upload("preparer", f"{base}/imports/statement", DATA / "statement-operating.ofx", None)
    s.upload(
        "preparer", f"{base}/imports/statement", DATA / "statement-deposits.csv", "bank-signed-us"
    )
    s.upload("preparer", f"{base}/imports/items", DATA / "ar-invoices.csv", "items-ar-invoices")
    s.upload("preparer", f"{base}/imports/items", DATA / "ap-bills.csv", "items-ap-bills")

    requested = s.post("preparer", f"{base}/runs", {"as_of": "2026-03-31", "mode": "full"})
    assert requested.status_code == 303
    run_url = requested.headers["location"].split("?")[0]
    processed = 0
    while process_one(s.container, owner="e2e-worker"):
        processed += 1
        assert processed < 20
    assert processed >= 1
    run_page = text_of(s.get("viewer", run_url))
    assert "Succeeded" in run_page and "settles INV-1001, INV-1002, INV-1003" in run_page

    preparer = Actor("user:preparer", frozenset({Role.PREPARER}))
    queue = list(review.list_proposals(s.container, preparer, ws, ProposalFilter(limit=200)))
    large = _find(queue, "settles INV-1010")  # 12,400.00 USD: above the 10,000.00 threshold
    partial = _find(queue, "part-pays INV-1005")  # 2,000.00 of 6,000.00 USD
    assert large.requires_two_approvals and not partial.requires_two_approvals
    installment_item = partial.proposal.allocations[0].item_id
    assert _open_amount(s, ws, installment_item) == 600_000

    # -- approvals -------------------------------------------------------------------------
    large_url = f"{base}/proposals/{large.proposal_uuid}"
    first = s.post("approver-a", f"{large_url}/approve", {"reason": "remittance on file"})
    assert first.headers["location"].endswith("done=partially_approved")
    same_person = s.post("approver-a", f"{large_url}/approve", {})
    assert same_person.status_code in (403, 409)
    second = s.post("approver-b", f"{large_url}/approve", {})
    assert second.headers["location"].endswith("done=approved")
    page = text_of(s.get("viewer", large_url))
    assert "Approvals recorded 2 of 2" in page

    partial_url = f"{base}/proposals/{partial.proposal_uuid}"
    approved = s.post("approver-b", f"{partial_url}/approve", {})
    assert approved.headers["location"].endswith("done=approved")
    # The approved partial reduces the effective open balance at once.
    assert _open_amount(s, ws, installment_item) == 400_000

    # -- file export, download, mark posted ------------------------------------------------
    export = s.post(
        "poster",
        f"{base}/exports",
        {"kind": "file", "proposal_uuid": [large.proposal_uuid, partial.proposal_uuid]},
    )
    assert export.status_code == 303, export.text
    export_url = export.headers["location"].split("?")[0]
    export_id = export_url.rsplit("/", 1)[1]
    assert export_id in s.get("viewer", f"{base}/exports").text
    package = s.get("poster", f"{export_url}/package.csv")
    rows = list(csv.DictReader(io.StringIO(package.text)))
    assert {r["proposal_uuid"] for r in rows} == {large.proposal_uuid, partial.proposal_uuid}
    assert s.get("poster", f"{export_url}/package.csv").content == package.content

    s.clock.advance(hours=2)
    for record in (large, partial):
        posted = s.post(
            "poster",
            f"{base}/proposals/{record.proposal_uuid}/mark-posted",
            {"note": f"imported from export {export_id}"},
        )
        assert posted.status_code == 303
        current = review.get_proposal(s.container, preparer, ws, record.proposal_uuid)
        assert current.state is ProposalState.POSTED

    # -- the accounting system now reports the payment: re-import after posting ------------
    s.clock.advance(hours=2)
    updated = tmp_path / "ar-invoices.csv"
    lines = (DATA / "ar-invoices.csv").read_text(encoding="utf-8").splitlines()
    lines = [
        line.replace('"6,000.00","6,000.00"', '"6,000.00","4,000.00"')
        if line.startswith("I-105,")
        else line.replace('"12,400.00","12,400.00"', '"12,400.00",0.00')
        if line.startswith("I-110,")
        else line
        for line in lines
    ]
    updated.write_text("\n".join(lines) + "\n", encoding="utf-8")
    s.upload("preparer", f"{base}/imports/items", updated, "items-ar-invoices")
    # Posted and reflected at source: counted once, not twice.
    assert _open_amount(s, ws, installment_item) == 400_000
    assert _open_amount(s, ws, large.proposal.allocations[0].item_id) == 0

    # -- audit -------------------------------------------------------------------------------
    audit = text_of(s.get("viewer", f"{base}/audit?verify=true"))
    assert "The chain is intact." in audit
    clear_ledger_env(monkeypatch)
    env = {"LEDGER_DATABASE_URL": s.db.dsn}
    verified = run(["verify-chain", "--workspace", ws], env=env)
    assert verified.exit_code == 0, verified.output
    assert "chain           intact" in verified.stdout
    migrated = run(["migrate"], env=env)
    assert migrated.exit_code == 0 and "no migrations applied" in migrated.stdout
    assert run(["check-config", "--require", "database"], env=env).exit_code == 0
