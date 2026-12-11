"""The checked-in OpenAPI document equals the one the code generates."""

from __future__ import annotations

import json
from pathlib import Path

from ledger.service.app import export_openapi, openapi_text

REPO_ROOT = Path(__file__).resolve().parents[2]
CHECKED_IN = REPO_ROOT / "openapi" / "ledger.openapi.json"


def test_checked_in_openapi_matches_generated_schema() -> None:
    assert CHECKED_IN.read_text(encoding="utf-8") == openapi_text(), (
        "openapi/ledger.openapi.json is out of date; regenerate it with "
        "ledger.service.app:export_openapi"
    )


def test_export_openapi_writes_the_same_document(tmp_path: Path) -> None:
    written = export_openapi(tmp_path / "out" / "ledger.openapi.json")
    assert written.read_text(encoding="utf-8") == openapi_text()


def test_schema_covers_the_api_surface() -> None:
    schema = json.loads(openapi_text())
    paths = schema["paths"]
    assert all(p.startswith("/api/v1/") for p in paths)
    for expected in (
        "/api/v1/healthz",
        "/api/v1/readyz",
        "/api/v1/workspaces/{workspace_id}/proposals/{proposal_uuid}/approve",
        "/api/v1/workspaces/{workspace_id}/runs/{run_id}/rederive",
        "/api/v1/webhooks/plaid",
        "/api/v1/webhooks/qbo",
        "/api/v1/connections/qbo/callback",
    ):
        assert expected in paths
    money = schema["components"]["schemas"]["MoneyOut"]
    assert set(money["properties"]) == {"currency", "minor", "display"}
    assert "Problem" in schema["components"]["schemas"]
