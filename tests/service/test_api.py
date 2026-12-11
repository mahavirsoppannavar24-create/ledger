"""JSON API behaviour through ``TestClient``: status codes, problem bodies, roles, limits."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from app.fakes import FakePlaidGateway
from app.support import World, make_world, settings
from ledger.app import review
from ledger.config.settings import Secret, TokenKey
from ledger.contracts.store import ConnectionStatus, Provider, SourceRejection
from ledger.errors import (
    DefectError,
    IntegrationUnavailable,
    ProviderError,
    TransientStoreError,
)
from ledger.service.app import create_app
from service.oidc_support import FakeIdentityProvider, SigningKey, mint, oidc_settings, rsa_key

ROLE_CLAIMS = {
    "viewer": ["ledger-viewer"],
    "preparer": ["ledger-preparer"],
    "approver": ["ledger-approver"],
    "approver2": ["ledger-approver"],
    "poster": ["ledger-poster"],
    "admin": ["ledger-admin"],
    "nobody": ["unmapped-role"],
}


@pytest.fixture(scope="module")
def signing() -> SigningKey:
    return rsa_key("api-key")


class Api:
    def __init__(self, world: World, client: TestClient, signing: SigningKey) -> None:
        self.world = world
        self.client = client
        self.signing = signing

    def headers(self, who: str) -> dict[str, str]:
        subject = "user:" + who
        token = mint(
            self.signing, now=self.world.clock.now(), subject=subject, roles=ROLE_CLAIMS[who]
        )
        return {"Authorization": f"Bearer {token}"}

    def ws(self, path: str = "") -> str:
        return f"/api/v1/workspaces/{self.world.workspace_id}{path}"


def _api(
    signing: SigningKey,
    *,
    oidc: Any = None,
    raise_errors: bool = True,
    token_keys: tuple[TokenKey, ...] = (),
    **parts: Any,
) -> Api:
    idp = FakeIdentityProvider([signing])
    base = settings(oidc=oidc if oidc is not None else oidc_settings(), token_keys=token_keys)
    world = make_world(settings=base, http_transport=idp.transport(), **parts)
    extra = APIRouter()

    @extra.get("/test/boom")
    def boom() -> None:
        raise RuntimeError("secret internal detail")

    @extra.get("/test/contention")
    def contention() -> None:
        raise TransientStoreError("concurrent update, retry the operation")

    @extra.get("/test/database-down")
    def database_down() -> None:
        raise IntegrationUnavailable("database", "no connection available", transient=True)

    @extra.get("/test/throttled")
    def throttled() -> None:
        raise ProviderError(
            "plaid",
            "too many webhook verification key lookups",
            provider_code="verification_key_lookup_throttled",
            retryable=True,
            retry_after_seconds=10,
        )

    @extra.get("/test/defect")
    def defect() -> None:
        raise DefectError("invariant broken: secret")

    app = create_app(world.c, extra_routers=[extra])
    return Api(world, TestClient(app, raise_server_exceptions=raise_errors), signing)


@pytest.fixture
def api(signing: SigningKey) -> Iterator[Api]:
    a = _api(signing)
    with a.client:
        yield a


def _problem(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    body: dict[str, Any] = response.json()
    assert set(body) == {"code", "message", "details", "request_id"}
    assert body["code"] == code
    assert body["request_id"] == response.headers["x-request-id"]
    return body


# -- probes, request ids ---------------------------------------------------------------------


def test_health_and_readiness(api: Api) -> None:
    response = api.client.get("/api/v1/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert api.client.get("/api/v1/readyz").json() == {
        "status": "ready",
        "database": "ok",
        "reason": None,
    }
    api.world.store.ping_error = OSError("connection refused")
    _problem(api.client.get("/api/v1/readyz"), 503, "not_ready")


def test_request_id_is_echoed_when_valid_and_generated_otherwise(api: Api) -> None:
    good = api.client.get("/api/v1/healthz", headers={"X-Request-ID": "trace-12345678"})
    assert good.headers["x-request-id"] == "trace-12345678"
    bad = api.client.get("/api/v1/healthz", headers={"X-Request-ID": "x<script>alert(1)"})
    assert bad.headers["x-request-id"] != "x<script>alert(1)"
    assert len(bad.headers["x-request-id"]) == 32


# -- authentication ---------------------------------------------------------------------------


def test_missing_or_invalid_token_is_401_with_problem_body(api: Api) -> None:
    body = _problem(api.client.get("/api/v1/workspaces"), 401, "authentication_failed")
    assert body["message"]
    response = api.client.get("/api/v1/workspaces", headers={"Authorization": "Bearer abc.def.ghi"})
    _problem(response, 401, "authentication_failed")
    assert response.headers["www-authenticate"].startswith("Bearer")


def test_every_protected_route_is_503_when_oidc_is_unavailable(signing: SigningKey) -> None:
    from ledger.config.settings import Unavailable

    a = _api(signing, oidc=Unavailable("LEDGER_OIDC_ISSUER is not set"))
    with a.client:
        body = _problem(
            a.client.get("/api/v1/workspaces", headers=a.headers("admin")),
            503,
            "integration_unavailable",
        )
        assert body["details"] == {"capability": "oidc", "reason": "LEDGER_OIDC_ISSUER is not set"}
        _problem(a.client.get(a.ws("/proposals")), 503, "integration_unavailable")
        # Probes stay public.
        assert a.client.get("/api/v1/healthz").status_code == 200


def test_me_and_capabilities(api: Api) -> None:
    me = api.client.get("/api/v1/me", headers=api.headers("approver"))
    assert me.json() == {"subject": "user:approver", "roles": ["approver"], "display_name": None}
    caps = api.client.get("/api/v1/capabilities", headers=api.headers("viewer")).json()
    by_name = {c["name"]: c for c in caps["capabilities"]}
    assert by_name["database"]["available"] is True
    assert by_name["plaid"] == {
        "name": "plaid",
        "available": False,
        "reason": "not configured in this test",
    }


def test_token_without_ledger_roles_is_authenticated_but_forbidden(api: Api) -> None:
    _problem(
        api.client.get("/api/v1/workspaces", headers=api.headers("nobody")),
        403,
        "permission_denied",
    )


# -- role matrix -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "status"),
    [("viewer", 403), ("preparer", 403), ("approver", 403), ("poster", 403), ("admin", 201)],
)
def test_only_admin_creates_workspaces(api: Api, who: str, status: int) -> None:
    response = api.client.post(
        "/api/v1/workspaces", json={"name": "Other Co"}, headers=api.headers(who)
    )
    assert response.status_code == status, response.text


@pytest.mark.parametrize(
    ("who", "status"),
    [("viewer", 403), ("preparer", 202), ("approver", 403), ("poster", 403), ("admin", 403)],
)
def test_only_preparer_requests_runs(api: Api, who: str, status: int) -> None:
    api.world.seed_sources()
    response = api.client.post(api.ws("/runs"), json={}, headers=api.headers(who))
    assert response.status_code == status, response.text


def test_period_locks_are_admin_only(api: Api) -> None:
    body = {"locked_through": "2026-02-28"}
    _problem(
        api.client.post(api.ws("/period-locks"), json=body, headers=api.headers("approver")),
        403,
        "permission_denied",
    )
    assert (
        api.client.post(
            api.ws("/period-locks"), json=body, headers=api.headers("admin")
        ).status_code
        == 201
    )


# -- review flow -----------------------------------------------------------------------------


def test_review_flow_with_money_rendering_and_four_eyes(api: Api) -> None:
    w = api.world
    t, i = w.seed_sources(amount="25000.00")
    record = w.add_proposal(t, [i], run_id=w.add_run(requested_by="user:preparer"))

    listed = api.client.get(api.ws("/proposals"), headers=api.headers("viewer"))
    assert listed.status_code == 200
    proposal = listed.json()[0]
    assert proposal["proposal"]["txn_amount"] == {
        "currency": "USD",
        "minor": 2_500_000,
        "display": t.amount.format(),
    }
    assert proposal["requires_two_approvals"] is True

    path = api.ws(f"/proposals/{record.proposal_uuid}/approve")
    _problem(
        api.client.post(path, json={}, headers=api.headers("preparer")), 403, "permission_denied"
    )
    first = api.client.post(path, json={"reason": "checked"}, headers=api.headers("approver"))
    assert first.status_code == 200
    assert first.json()["final"] is False
    again = _problem(
        api.client.post(path, json={}, headers=api.headers("approver")), 403, "permission_denied"
    )
    assert again["details"]["reason"] == "four_eyes_same_approver"
    second = api.client.post(path, json={}, headers=api.headers("approver2"))
    assert second.json()["final"] is True
    assert second.json()["proposal"]["state"] == "approved"


def test_stale_proposal_is_409_and_withdrawn(api: Api) -> None:
    w = api.world
    t, i = w.seed_sources()
    record = w.add_proposal(t, [i])
    w.store.ws(w.workspace_id).txns[t.txn_id] = replace(t, version="moved")
    body = _problem(
        api.client.post(
            api.ws(f"/proposals/{record.proposal_uuid}/approve"),
            json={},
            headers=api.headers("approver"),
        ),
        409,
        "stale_proposal",
    )
    assert body["details"]["reasons"]
    fetched = api.client.get(
        api.ws(f"/proposals/{record.proposal_uuid}"), headers=api.headers("viewer")
    )
    assert fetched.json()["state"] == "stale"


def test_reject_needs_a_reason_and_validation_errors_are_problems(api: Api) -> None:
    w = api.world
    t, i = w.seed_sources()
    record = w.add_proposal(t, [i])
    path = api.ws(f"/proposals/{record.proposal_uuid}/reject")
    body = _problem(
        api.client.post(path, json={}, headers=api.headers("preparer")), 422, "request_invalid"
    )
    assert body["details"]["errors"]
    _problem(
        api.client.post(path, json={"reason": "x", "extra": 1}, headers=api.headers("preparer")),
        422,
        "request_invalid",
    )
    assert (
        api.client.post(
            path, json={"reason": "duplicate"}, headers=api.headers("preparer")
        ).status_code
        == 200
    )


def test_unknown_workspace_and_proposal_are_404(api: Api) -> None:
    missing = "/api/v1/workspaces/00000000-0000-4000-8000-000000000000/proposals"
    _problem(api.client.get(missing, headers=api.headers("viewer")), 404, "not_found")
    _problem(
        api.client.get(
            api.ws("/proposals/00000000-0000-4000-8000-000000000001"), headers=api.headers("viewer")
        ),
        404,
        "not_found",
    )
    _problem(
        api.client.get("/api/v1/workspaces/not-a-uuid/proposals", headers=api.headers("viewer")),
        422,
        "request_invalid",
    )


def test_export_and_download(api: Api) -> None:
    w = api.world
    t, i = w.seed_sources()
    record = w.add_proposal(t, [i])
    review.approve(w.c, review_actor(), w.workspace_id, record.proposal_uuid)
    body = {"kind": "file", "proposal_uuids": [record.proposal_uuid]}
    _problem(
        api.client.post(api.ws("/exports"), json=body, headers=api.headers("approver")),
        403,
        "permission_denied",
    )
    created = api.client.post(api.ws("/exports"), json=body, headers=api.headers("poster"))
    assert created.status_code == 201
    export_id = created.json()["export_id"]
    download = api.client.get(
        api.ws(f"/exports/{export_id}/download"), headers=api.headers("viewer")
    )
    assert download.status_code == 200
    assert download.headers["content-type"].startswith("text/csv")
    assert "attachment" in download.headers["content-disposition"]
    as_json = api.client.get(
        api.ws(f"/exports/{export_id}/download?format=json"), headers=api.headers("viewer")
    )
    assert json.loads(as_json.content)["format"] == "ledger-export/1"


def review_actor():  # type: ignore[no-untyped-def]
    from app.support import APPROVER_A

    return APPROVER_A


# -- uploads ---------------------------------------------------------------------------------


def test_upload_over_the_limit_is_413_before_the_body_is_read(api: Api) -> None:
    api.world.seed_sources()
    response = api.client.post(
        api.ws("/documents"),
        files={"file": ("big.pdf", b"x" * 5000, "application/pdf")},
        headers=api.headers("preparer"),
    )
    body = _problem(response, 413, "payload_too_large")
    assert body["details"]["max_bytes"] == 4096


def test_streamed_body_without_length_is_counted(api: Api) -> None:
    def chunks() -> Iterator[bytes]:
        for _ in range(10):
            yield b"y" * 1000

    response = api.client.post(
        "/api/v1/webhooks/plaid", content=chunks(), headers={"Content-Type": "application/json"}
    )
    _problem(response, 413, "payload_too_large")


def test_small_upload_is_stored_and_extraction_reported_unavailable(api: Api) -> None:
    _, i = api.world.seed_sources()
    response = api.client.post(
        api.ws("/documents"),
        data={"item_id": i.item_id},
        files={"file": ("inv.pdf", b"%PDF-1.7 small", "application/pdf")},
        headers=api.headers("preparer"),
    )
    assert response.status_code == 201, response.text
    assert response.json()["extraction"]["status"] == "unavailable"
    document_id = response.json()["document"]["document_id"]
    content = api.client.get(
        api.ws(f"/documents/{document_id}/content"), headers=api.headers("viewer")
    )
    assert content.content == b"%PDF-1.7 small"
    assert content.headers["content-type"] == "application/octet-stream"


def test_failures_a_retry_can_clear_answer_503_with_retry_after(api: Api) -> None:
    contention = _problem(api.client.get("/test/contention"), 503, "conflict_retry")
    assert contention["message"].startswith("concurrent update")
    assert api.client.get("/test/contention").headers["retry-after"] == "1"
    down = api.client.get("/test/database-down")
    _problem(down, 503, "integration_unavailable")
    assert down.headers["retry-after"] == "5"
    throttled = api.client.get("/test/throttled")
    body = _problem(throttled, 503, "provider_error")
    assert body["details"]["provider_code"] == "verification_key_lookup_throttled"
    assert throttled.headers["retry-after"] == "10"


# -- connections -----------------------------------------------------------------------------

_TOKEN_KEY = TokenKey("k1", Secret(base64.b64encode(b"\x01" * 32).decode()))


def test_plaid_update_mode_repairs_the_same_connection(signing: SigningKey) -> None:
    gateway = FakePlaidGateway()
    a = _api(signing, plaid=gateway, token_keys=(_TOKEN_KEY,))
    with a.client:
        created = a.client.post(
            a.ws("/connections/plaid/exchange"),
            json={"public_token": "pub-1"},
            headers=a.headers("admin"),
        )
        assert created.status_code == 201, created.text
        conn_id = created.json()["connection"]["connection_id"]
        assert created.json()["connection"]["rejected_records"] == 0
        with a.world.store.unit_of_work(a.world.workspace_id, review_actor()) as uow:
            uow.connections.set_status(
                conn_id, ConnectionStatus.REAUTHORIZATION_REQUIRED, "ITEM_LOGIN_REQUIRED"
            )
        update = f"/connections/{conn_id}/plaid/update-link-token"
        _problem(
            a.client.post(a.ws(update), headers=a.headers("preparer")), 403, "permission_denied"
        )
        token = a.client.post(a.ws(update), headers=a.headers("admin"))
        assert token.status_code == 200, token.text
        assert gateway.link_tokens[-1][1] == "access-for-pub-1"
        complete = f"/connections/{conn_id}/plaid/update-complete"
        gateway.item_error = "ITEM_LOGIN_REQUIRED"
        _problem(a.client.post(a.ws(complete), headers=a.headers("admin")), 409, "conflict")
        gateway.item_error = None
        done = a.client.post(a.ws(complete), headers=a.headers("admin"))
        assert done.status_code == 200, done.text
        assert done.json()["connection"]["connection_id"] == conn_id
        assert done.json()["connection"]["status"] == "active"


def test_connection_rejections_are_listed(signing: SigningKey) -> None:
    a = _api(signing)
    with a.client:
        with a.world.store.unit_of_work(a.world.workspace_id, review_actor()) as uow:
            conn = uow.connections.create(Provider.PLAID, "item-r", "Bank")
            uow.connections.record_rejections(
                conn.connection_id,
                [SourceRejection("t-1", "account_not_mapped", {"plaid_account_id": "acc"})],
            )
        listed = a.client.get(a.ws("/connections"), headers=a.headers("viewer"))
        assert [c["rejected_records"] for c in listed.json()] == [1]
        rows = a.client.get(
            a.ws(f"/connections/{conn.connection_id}/rejections"), headers=a.headers("viewer")
        )
        assert rows.status_code == 200, rows.text
        (row,) = rows.json()
        assert row["external_id"] == "t-1" and row["reason"] == "account_not_mapped"
        assert row["details"] == {"plaid_account_id": "acc"}


# -- webhooks --------------------------------------------------------------------------------


def test_webhooks_require_a_valid_signature(signing: SigningKey) -> None:
    a = _api(signing, plaid=FakePlaidGateway())
    with a.client:
        with a.world.store.unit_of_work(a.world.workspace_id, review_actor()) as uow:
            uow.connections.create(Provider.PLAID, "item-123", "Bank")
        body = json.dumps(
            {
                "webhook_type": "TRANSACTIONS",
                "webhook_code": "SYNC_UPDATES_AVAILABLE",
                "item_id": "item-123",
            }
        ).encode()
        _problem(
            a.client.post("/api/v1/webhooks/plaid", content=body),
            401,
            "webhook_verification_failed",
        )
        _problem(
            a.client.post(
                "/api/v1/webhooks/plaid", content=body, headers={"Plaid-Verification": "forged"}
            ),
            401,
            "webhook_verification_failed",
        )
        ok = a.client.post(
            "/api/v1/webhooks/plaid",
            content=body,
            headers={"Plaid-Verification": "valid-plaid-signature"},
        )
        assert ok.status_code == 200
        assert len(ok.json()["jobs"]) == 1
        # QuickBooks is not configured here: 503, never accepted unverified.
        _problem(
            a.client.post("/api/v1/webhooks/qbo", content=b"{}"), 503, "integration_unavailable"
        )


# -- unexpected errors -----------------------------------------------------------------------


def test_unexpected_errors_and_defects_hide_details_behind_an_incident_id(
    signing: SigningKey,
) -> None:
    a = _api(signing, raise_errors=False)
    with a.client:
        boom = a.client.get("/test/boom")
        assert boom.status_code == 500
        body = boom.json()
        assert body["code"] == "internal_error"
        assert "secret" not in boom.text
        assert len(body["details"]["incident_id"]) == 32
        defect = a.client.get("/test/defect")
        assert defect.status_code == 500
        assert defect.json()["code"] == "defect"
        assert "secret" not in defect.text
        assert defect.json()["details"]["incident_id"]


# -- cross-site requests ---------------------------------------------------------------------

PUBLIC_ORIGIN = "https://ledger.example.test"


def _browser_api(signing: SigningKey, *, public_origin: str | None) -> Api:
    a = _api(signing)
    http = replace(a.world.c.settings.http, public_origin=public_origin)
    a.world.c = replace(a.world.c, settings=replace(a.world.c.settings, http=http))
    app = create_app(a.world.c)
    return Api(a.world, TestClient(app), signing)


@pytest.mark.parametrize(
    "browser_headers",
    [
        {"Origin": "https://evil.example.test"},
        # A sibling subdomain is the same site (SameSite=lax cookies flow) but another origin.
        {"Origin": "https://files.example.test", "Sec-Fetch-Site": "same-site"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Origin": "null"},
    ],
)
def test_cross_site_form_post_with_a_valid_token_is_refused(
    signing: SigningKey, browser_headers: dict[str, str]
) -> None:
    """An HTML form on another origin can send a multipart POST without a CORS preflight; the
    proxy would attach the user's bearer token. The API must refuse it before any handler."""
    a = _browser_api(signing, public_origin=PUBLIC_ORIGIN)
    commits = a.world.store.commits
    with a.client:
        response = a.client.post(
            a.ws("/imports/items"),
            data={"profile": "items-ar-invoices"},
            files={"file": ("items.csv", b"doc,amount\nINV-9,10.00\n", "text/csv")},
            headers={**a.headers("preparer"), **browser_headers},
        )
        body = _problem(response, 403, "permission_denied")
        assert body["details"]["reason"] in {"origin_mismatch", "cross_site"}
        disconnect = a.client.post(
            a.ws(f"/connections/{a.world.workspace_id}/disconnect"),
            headers={**a.headers("admin"), **browser_headers},
        )
        _problem(disconnect, 403, "permission_denied")
    assert a.world.store.commits == commits  # no unit of work ran


def test_same_origin_browsers_and_non_browser_clients_pass(signing: SigningKey) -> None:
    a = _browser_api(signing, public_origin=PUBLIC_ORIGIN)
    with a.client:
        same_origin = a.client.post(
            a.ws("/runs"),
            json={},
            headers={
                **a.headers("preparer"),
                "Origin": PUBLIC_ORIGIN + "/",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert same_origin.status_code == 202, same_origin.text
        plain_client = a.client.post(a.ws("/runs"), json={}, headers=a.headers("preparer"))
        assert plain_client.status_code == 202, plain_client.text
        # Reads are never refused: a cross-site page cannot read the response anyway.
        read = a.client.get(
            a.ws("/runs"), headers={**a.headers("viewer"), "Origin": "https://evil.example.test"}
        )
        assert read.status_code == 200


def test_browser_origin_is_refused_when_no_public_origin_is_configured(
    signing: SigningKey,
) -> None:
    a = _browser_api(signing, public_origin=None)
    with a.client:
        response = a.client.post(
            a.ws("/runs"),
            json={},
            headers={**a.headers("preparer"), "Origin": "https://ledger.example.test"},
        )
        _problem(response, 403, "permission_denied")


def test_webhooks_are_not_subject_to_the_origin_rule(signing: SigningKey) -> None:
    a = _browser_api(signing, public_origin=PUBLIC_ORIGIN)
    with a.client:
        response = a.client.post(
            "/api/v1/webhooks/plaid",
            content=b"{}",
            headers={"Origin": "https://evil.example.test"},
        )
        # Reaches the handler: Plaid is not configured in this world.
        _problem(response, 503, "integration_unavailable")
