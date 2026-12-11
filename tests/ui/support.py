"""A review-interface client over the in-memory world of ``app.support``.

Tokens come from the local test identity provider (``service.oidc_support``); every POST
carries the configured public origin unless a test says otherwise, as a browser on the
interface's own pages would.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, replace
from typing import Any

from fastapi.testclient import TestClient

from app.support import World, make_world, settings
from ledger.app.container import ProfileLoaders
from ledger.app.wiring import resolve
from ledger.config.settings import HttpSettings
from ledger.service.app import create_app
from ledger.service.ui import build_ui_router
from service.oidc_support import FakeIdentityProvider, SigningKey, mint, oidc_settings
from testkit.builders import REPO_ROOT

# The response type of ``TestClient`` (its HTTP client package varies across versions).
Response = Any

ORIGIN = "https://ledger.example.test"

ROLES = {
    "viewer": ["ledger-viewer"],
    "preparer": ["ledger-preparer"],
    "approver-a": ["ledger-approver"],
    "approver-b": ["ledger-approver"],
    "poster": ["ledger-poster"],
    "admin": ["ledger-admin"],
}


@dataclass
class UiClient:
    world: World
    client: TestClient
    signing: SigningKey

    @property
    def ws(self) -> str:
        return f"/ui/w/{self.world.workspace_id}"

    def auth(self, who: str) -> dict[str, str]:
        token = mint(
            self.signing, now=self.world.clock.now(), subject=f"user:{who}", roles=ROLES[who]
        )
        return {"Authorization": f"Bearer {token}"}

    def get(self, who: str | None, path: str, **kwargs: Any) -> Response:
        headers = self.auth(who) if who else {}
        return self.client.get(path, headers=headers, **kwargs)

    def post(
        self,
        who: str,
        path: str,
        data: Any = None,
        *,
        origin: str | None = ORIGIN,
        extra_headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> Response:
        headers = self.auth(who)
        if origin is not None:
            headers["Origin"] = origin
        headers.update(extra_headers or {})
        return self.client.post(path, data=data, headers=headers, follow_redirects=False, **kwargs)


def make_ui(signing: SigningKey, *, public_origin: str | None = ORIGIN) -> UiClient:
    idp = FakeIdentityProvider([signing])
    base = settings(
        oidc=oidc_settings(),
        http=HttpSettings(public_origin=public_origin, max_upload_bytes=1 << 20),
    )
    base = replace(base, profile_dir=REPO_ROOT / "examples" / "profiles")
    world = make_world(
        settings=base,
        http_transport=idp.transport(),
        statement_parser=resolve("statement_parser")(),
        profiles=ProfileLoaders(
            load_bank_profile=resolve("bank_profile"),
            load_items_profile=resolve("items_profile"),
        ),
    )
    app = create_app(world.c, extra_routers=[build_ui_router(world.c)])
    return UiClient(world, TestClient(app, base_url=ORIGIN), signing)


def text_of(response: Response) -> str:
    """Page text with tags removed and whitespace collapsed, for content assertions."""
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", response.text)).strip())
