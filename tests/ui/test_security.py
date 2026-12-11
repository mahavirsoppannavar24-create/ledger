"""Identity and cross-site rules of the review interface."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from ledger.contracts.store import ProposalState
from service.oidc_support import SigningKey, rsa_key
from ui.support import ORIGIN, UiClient, make_ui


@pytest.fixture(scope="module")
def signing() -> SigningKey:
    return rsa_key("ui-security-key")


@pytest.fixture
def ui(signing: SigningKey) -> Iterator[UiClient]:
    u = make_ui(signing)
    with u.client:
        yield u


def _open_proposal(ui: UiClient) -> str:
    t, i = ui.world.seed_sources(amount="1000.00")
    return ui.world.add_proposal(t, [i]).proposal_uuid


def _state(ui: UiClient, proposal_uuid: str) -> ProposalState:
    return ui.world.store.ws(ui.world.workspace_id).proposals[proposal_uuid].state


def test_pages_need_the_forwarded_bearer_token(ui: UiClient) -> None:
    response = ui.get(None, "/ui/")
    assert response.status_code == 401
    assert "Sign in through your organisation" in response.text
    forged = ui.client.get("/ui/", headers={"Authorization": "Bearer not.a.token"})
    assert forged.status_code == 401


def test_responses_carry_security_headers_and_set_no_cookies(ui: UiClient) -> None:
    response = ui.get("viewer", "/ui/")
    csp = response.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "form-action 'self'" in csp
    assert "frame-ancestors 'none'" in csp and "script-src" not in csp
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers
    css = ui.get(None, "/ui/static/ledger.css")
    assert css.status_code == 200 and css.headers["content-type"].startswith("text/css")
    assert ":focus-visible" in css.text


@pytest.mark.parametrize(
    ("origin", "extra"),
    [
        (None, {}),
        ("https://attacker.example", {}),
        ("null", {}),
        (ORIGIN, {"Sec-Fetch-Site": "cross-site"}),
        (ORIGIN, {"Sec-Fetch-Site": "same-site"}),
    ],
)
def test_changes_from_another_origin_are_refused(
    ui: UiClient, origin: str | None, extra: dict[str, str]
) -> None:
    proposal_uuid = _open_proposal(ui)
    response = ui.post(
        "approver-a",
        f"{ui.ws}/proposals/{proposal_uuid}/approve",
        {},
        origin=origin,
        extra_headers=extra,
    )
    assert response.status_code == 403
    assert "submitted from the review interface itself" in response.text
    assert _state(ui, proposal_uuid) is ProposalState.OPEN


def test_same_origin_with_fetch_metadata_is_accepted(ui: UiClient) -> None:
    proposal_uuid = _open_proposal(ui)
    response = ui.post(
        "approver-a",
        f"{ui.ws}/proposals/{proposal_uuid}/approve",
        {},
        origin=ORIGIN + "/",
        extra_headers={"Sec-Fetch-Site": "same-origin"},
    )
    assert response.status_code == 303
    assert _state(ui, proposal_uuid) is ProposalState.APPROVED


def test_origin_is_checked_before_the_token(ui: UiClient) -> None:
    response = ui.client.post(
        f"{ui.ws}/proposals/00000000-0000-4000-8000-000000000000/approve",
        headers={"Origin": "https://attacker.example"},
        follow_redirects=False,
    )
    assert response.status_code == 403


def test_without_a_public_origin_no_change_is_accepted(signing: SigningKey) -> None:
    ui = make_ui(signing, public_origin=None)
    with ui.client:
        proposal_uuid = _open_proposal(ui)
        response = ui.post("approver-a", f"{ui.ws}/proposals/{proposal_uuid}/approve", {})
        assert response.status_code == 500
        assert "LEDGER_PUBLIC_ORIGIN" in response.text
        assert _state(ui, proposal_uuid) is ProposalState.OPEN
        # Reading still works.
        assert ui.get("viewer", f"{ui.ws}/proposals/{proposal_uuid}").status_code == 200


def test_the_ui_is_not_part_of_the_api_schema(ui: UiClient) -> None:
    paths = ui.client.get("/api/v1/openapi.json").json()["paths"]
    assert not any(p.startswith("/ui") for p in paths)
