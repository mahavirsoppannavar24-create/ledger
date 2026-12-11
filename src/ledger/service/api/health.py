"""Liveness, readiness, capabilities and the caller's identity."""

from __future__ import annotations

import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from ledger import __version__
from ledger.app import audit
from ledger.config.settings import Unavailable
from ledger.service.api.deps import ActorDep, ContainerDep
from ledger.service.api.schemas import (
    CapabilitiesOut,
    CapabilityOut,
    HealthOut,
    ReadyOut,
    WhoAmIOut,
)
from ledger.service.errors import PROBLEM_RESPONSES, Problem, problem_response

log = logging.getLogger("ledger.service.health")

router = APIRouter()  # unauthenticated probes
api_router = APIRouter()  # authenticated service information


@router.get("/healthz", response_model=HealthOut, tags=["health"])
def healthz() -> HealthOut:
    """The process is up. No dependency is checked."""
    return HealthOut(status="ok", version=__version__)


@router.get(
    "/readyz",
    response_model=ReadyOut,
    tags=["health"],
    responses={503: {"model": Problem, "description": "The database is not reachable."}},
)
def readyz(container: ContainerDep) -> ReadyOut | JSONResponse:
    """The database answers a ping."""
    store = container.store
    if isinstance(store, Unavailable):
        return problem_response(
            503, "not_ready", "the database is not configured", {"reason": store.reason}
        )
    try:
        store.ping()
    except Exception as exc:  # any failure means "not ready"; the driver's errors vary
        log.warning("readiness ping failed: %s", type(exc).__name__)
        return problem_response(
            503, "not_ready", "the database is not reachable", {"error": type(exc).__name__}
        )
    return ReadyOut(status="ready", database="ok")


@api_router.get(
    "/capabilities", response_model=CapabilitiesOut, tags=["service"], responses=PROBLEM_RESPONSES
)
def capabilities(container: ContainerDep, actor: ActorDep) -> CapabilitiesOut:
    """What this deployment can do, and why not where it cannot."""
    return CapabilitiesOut(
        capabilities=[CapabilityOut.of(c) for c in audit.capabilities(container, actor)]
    )


@api_router.get("/me", response_model=WhoAmIOut, tags=["service"], responses=PROBLEM_RESPONSES)
def me(actor: ActorDep) -> WhoAmIOut:
    """The verified caller and the ledger roles mapped from the token."""
    return WhoAmIOut(
        subject=actor.subject,
        roles=sorted(r.value for r in actor.roles),
        display_name=actor.display_name,
    )
