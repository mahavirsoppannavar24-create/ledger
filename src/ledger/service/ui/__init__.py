"""Server-rendered review interface, mounted at ``/ui`` by ``ledger serve``.

``build_ui_router(container)`` returns the router; ``create_app(container,
extra_routers=[build_ui_router(container)])`` mounts it next to the JSON API. Pages: runs,
proposal queue and detail (evidence terms, margin, alternatives, citations, approvals),
exceptions, manual match builder with a server-side balance check, imports, exports, connections
and capabilities, audit chain verification. Works without JavaScript; see ``security`` for the
identity and same-origin rules.
"""

from __future__ import annotations

from ledger.service.ui.routes import PREFIX, build_ui_router

__all__ = ["PREFIX", "build_ui_router"]
