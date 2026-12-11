"""JSON API routers (mounted under ``/api/v1`` by ``ledger.service.app``)."""

from __future__ import annotations

from fastapi import APIRouter

from ledger.service.api import (
    connections,
    documents,
    exports,
    health,
    review,
    runs,
    sources,
    webhooks,
    workspaces,
)

API_PREFIX = "/api/v1"


def api_router() -> APIRouter:
    """Every route of the service, versioned under ``/api/v1``."""
    router = APIRouter(prefix=API_PREFIX)
    router.include_router(health.router)
    router.include_router(health.api_router)
    for module in (workspaces, sources, runs, review, exports, documents, connections, webhooks):
        router.include_router(module.router)
    return router
