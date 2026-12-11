"""Provider webhooks. Unauthenticated by bearer token: each request is authenticated by the
provider's signature over the raw body, verified before anything else is done with it."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Header, Request
from starlette.concurrency import run_in_threadpool

from ledger.app import webhooks
from ledger.service.api.deps import ContainerDep
from ledger.service.api.schemas import WebhookOut
from ledger.service.errors import Problem

router = APIRouter(
    tags=["webhooks"],
    responses={
        401: {"model": Problem, "description": "Missing or invalid provider signature."},
        413: {"model": Problem, "description": "The body exceeds the size limit."},
        503: {"model": Problem, "description": "The provider integration is not configured."},
    },
)


@router.post("/webhooks/plaid", response_model=WebhookOut)
async def plaid_webhook(
    request: Request,
    container: ContainerDep,
    plaid_verification: Annotated[str | None, Header(alias="Plaid-Verification")] = None,
) -> WebhookOut:
    """Verified with the ``Plaid-Verification`` JWT (ES256, body SHA-256 claim)."""
    body = await request.body()
    outcome = await run_in_threadpool(
        webhooks.handle_plaid_webhook,
        container,
        body=body,
        verification_header=plaid_verification,
    )
    return WebhookOut.of(outcome)


@router.post("/webhooks/qbo", response_model=WebhookOut)
async def qbo_webhook(
    request: Request,
    container: ContainerDep,
    intuit_signature: Annotated[str | None, Header(alias="intuit-signature")] = None,
) -> WebhookOut:
    """Verified with the ``intuit-signature`` HMAC-SHA256 of the body (verifier token)."""
    body = await request.body()
    outcome = await run_in_threadpool(
        webhooks.handle_qbo_webhook,
        container,
        body=body,
        signature_header=intuit_signature,
    )
    return WebhookOut.of(outcome)
