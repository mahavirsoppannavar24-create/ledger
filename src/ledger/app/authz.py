"""Role-based authorisation.

Roles come from the identity provider (mapped in ``ledger.service.auth``); this module decides
what each role may do. Every use case calls ``require`` before touching the store, so a
forbidden request never opens a transaction.

The matrix separates duties deliberately: the administrator configures (rule sets,
connections, period locks, workspaces) but cannot approve or post; approval and posting are
distinct roles; preparing a match never implies approving it (that is additionally enforced
per proposal in ``ledger.app.review``).
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Final

from ledger.domain import Actor, Role
from ledger.errors import PermissionDenied


class Permission(StrEnum):
    READ = "read"
    IMPORT = "import"
    REQUEST_RUN = "request_run"
    REDERIVE = "rederive"
    MANUAL_MATCH = "manual_match"
    REJECT = "reject"
    APPROVE = "approve"
    RESOLVE_EXCEPTION = "resolve_exception"
    UPLOAD_DOCUMENT = "upload_document"
    SYNC = "sync"
    EXPORT = "export"
    MARK_POSTED = "mark_posted"
    MANAGE_RULESETS = "manage_rulesets"
    MANAGE_CONNECTIONS = "manage_connections"
    LOCK_PERIOD = "lock_period"
    MANAGE_WORKSPACES = "manage_workspaces"


ROLE_PERMISSIONS: Final[Mapping[Role, frozenset[Permission]]] = {
    Role.VIEWER: frozenset({Permission.READ}),
    Role.PREPARER: frozenset(
        {
            Permission.READ,
            Permission.IMPORT,
            Permission.REQUEST_RUN,
            Permission.REDERIVE,
            Permission.MANUAL_MATCH,
            Permission.REJECT,
            Permission.RESOLVE_EXCEPTION,
            Permission.UPLOAD_DOCUMENT,
            Permission.SYNC,
        }
    ),
    Role.APPROVER: frozenset(
        {
            Permission.READ,
            Permission.REDERIVE,
            Permission.APPROVE,
            Permission.REJECT,
            Permission.RESOLVE_EXCEPTION,
        }
    ),
    Role.POSTER: frozenset({Permission.READ, Permission.EXPORT, Permission.MARK_POSTED}),
    Role.ADMIN: frozenset(
        {
            Permission.READ,
            Permission.REDERIVE,
            Permission.MANAGE_RULESETS,
            Permission.MANAGE_CONNECTIONS,
            Permission.LOCK_PERIOD,
            Permission.MANAGE_WORKSPACES,
            Permission.SYNC,
        }
    ),
}


def permissions_of(actor: Actor) -> frozenset[Permission]:
    granted: set[Permission] = set()
    for role in actor.roles:
        granted |= ROLE_PERMISSIONS.get(role, frozenset())
    return frozenset(granted)


def require(actor: Actor, permission: Permission) -> None:
    """Raise ``PermissionDenied`` unless one of the actor's roles grants ``permission``.

    System actors (worker, webhook routing) carry no roles and therefore pass no check: they
    never enter through these use cases, only through the worker and webhook entry points.
    """
    if permission not in permissions_of(actor):
        holders = sorted(r.value for r, perms in ROLE_PERMISSIONS.items() if permission in perms)
        raise PermissionDenied(
            f"{permission.value} requires one of the roles {holders}",
            details={"permission": permission.value, "roles_with_permission": holders},
        )
