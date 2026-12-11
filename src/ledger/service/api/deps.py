"""Shared request dependencies: the container, the authenticated actor, bounded uploads."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import Depends, Header, Path, Request, UploadFile

from ledger.app.container import AppContainer
from ledger.domain import Actor
from ledger.errors import InputError
from ledger.service.auth import Authenticator


def get_container(request: Request) -> AppContainer:
    container: AppContainer = request.app.state.container
    return container


def get_actor(
    request: Request,
    authorization: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> Actor:
    """The verified caller. 503 when OIDC is not configured, 401 for a missing or invalid
    token. Role checks happen in the use cases (``ledger.app.authz``)."""
    authenticator: Authenticator = request.app.state.authenticator
    actor = authenticator.authenticate(authorization)
    request.state.actor_subject = actor.subject
    return actor


ContainerDep = Annotated[AppContainer, Depends(get_container)]
ActorDep = Annotated[Actor, Depends(get_actor)]
WorkspaceId = Annotated[uuid.UUID, Path(description="Workspace id.")]


def read_upload(request: Request, upload: UploadFile) -> bytes:
    """The uploaded file's bytes, bounded by the configured maximum upload size (the
    middleware bounds the whole request; this bounds the part)."""
    container: AppContainer = request.app.state.container
    limit = container.settings.http.max_upload_bytes
    content = upload.file.read(limit + 1)
    if len(content) > limit:
        raise InputError(
            f"the file is larger than {limit} bytes", details={"max_upload_bytes": limit}
        )
    return content
