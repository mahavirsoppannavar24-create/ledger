"""Classification of job failures into retryable and final.

The rule: retry what another attempt can plausibly fix (network, provider 5xx/429, a database
hiccup, an unknown exception bounded by ``max_attempts``); fail immediately what is
deterministic (bad input, defects, missing configuration, revoked credentials). Retrying a
deterministic failure only delays the operator signal and multiplies provider calls.

Database hiccups are typed by the store: a deadlock, a serialisation failure or a lock wait
that ran into ``statement_timeout`` is a ``TransientStoreError``; a dropped connection or an
exhausted pool is ``IntegrationUnavailable("database", transient=True)``. A constraint
violation stays a plain ``ConflictError`` and a missing ``LEDGER_DATABASE_URL`` a non-transient
``IntegrationUnavailable``, so neither is retried. A driver error that reached the runner
untranslated is classified by its SQLSTATE (``ledger.errors.is_transient_sqlstate``).
"""

from __future__ import annotations

from typing import Final

import httpx
import psycopg

from ledger.errors import (
    ConfigurationError,
    ConflictError,
    DefectError,
    FencingError,
    InputError,
    IntegrationError,
    IntegrationUnavailable,
    LedgerError,
    ProviderError,
    ReauthorizationRequired,
    TransientStoreError,
    is_transient_sqlstate,
)

MAX_ERROR_LENGTH: Final = 2000

_MAX_CAUSE_DEPTH: Final = 16


def _causes(exc: BaseException) -> list[BaseException]:
    """``exc`` and its explicit and implicit causes, outermost first, without cycles."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(chain) < _MAX_CAUSE_DEPTH:
        seen.add(id(current))
        chain.append(current)
        if current.__cause__ is not None:
            current = current.__cause__
        else:
            current = None if current.__suppress_context__ else current.__context__
    return chain


def is_transient_database_failure(exc: BaseException) -> bool:
    """True when ``exc`` is, or was raised from, a database failure a retry can clear."""
    for cause in _causes(exc):
        if isinstance(cause, TransientStoreError):
            return True
        if isinstance(cause, IntegrationUnavailable) and cause.capability == "database":
            return cause.transient
        if isinstance(cause, psycopg.OperationalError):
            return is_transient_sqlstate(cause.sqlstate)
    return False


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, FencingError):
        return False
    if isinstance(exc, ReauthorizationRequired):
        return False
    if isinstance(exc, ProviderError):
        return exc.retryable
    if isinstance(exc, LedgerError) and is_transient_database_failure(exc):
        return True
    if isinstance(exc, IntegrationError | InputError | DefectError | ConfigurationError):
        return False
    if isinstance(exc, ConflictError):
        return False
    if isinstance(exc, LedgerError):
        return False
    if isinstance(exc, httpx.TransportError | TimeoutError | OSError | ConnectionError):
        return True
    # Unknown failure: possibly transient (e.g. a driver error a repository did not translate).
    # Retried with backoff, bounded by the job's max_attempts.
    return True


def is_defect(exc: BaseException) -> bool:
    """Failures that indicate a bug and must be logged with an incident id."""
    if isinstance(exc, DefectError):
        return True
    if isinstance(exc, LedgerError | OSError):
        return False
    return not is_transient_database_failure(exc)


def failure_message(exc: BaseException, incident_id: str | None = None) -> str:
    code = exc.code if isinstance(exc, LedgerError) else exc.__class__.__name__
    text = f"{code}: {exc}"
    if incident_id is not None:
        text += f" (incident {incident_id})"
    return text[:MAX_ERROR_LENGTH]
