"""Typed error hierarchy.

Every error carries a stable machine-readable ``code`` (used in API problem responses, event
payloads and CLI exit reporting) and a human-readable message that says what to do next.

Distinguish three families:

* ``InputError`` -- the caller supplied something unusable (bad file, unknown currency).
* ``IntegrationError`` -- an external provider failed, refused, or is not configured.
* ``DefectError`` -- an internal invariant was violated. These are bugs: they fail the operation
  loudly and are never converted into business exceptions for a reviewer.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final


class LedgerError(Exception):
    """Base class. ``code`` is stable; ``message`` is for humans."""

    code: str = "ledger_error"

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details: Mapping[str, Any] = dict(details or {})

    def __str__(self) -> str:
        return self.message


# --------------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------------


class ConfigurationError(LedgerError):
    """A setting is missing or malformed. ``setting`` names the variable or rule-set path."""

    code = "configuration_error"

    def __init__(self, setting: str, problem: str) -> None:
        super().__init__(f"{setting}: {problem}", details={"setting": setting})
        self.setting = setting


class RulesetError(ConfigurationError):
    code = "ruleset_error"


# --------------------------------------------------------------------------------------------
# Money
# --------------------------------------------------------------------------------------------


class MoneyError(LedgerError):
    code = "money_error"


class CurrencyMismatchError(MoneyError):
    code = "currency_mismatch"

    def __init__(self, expected: str, actual: str) -> None:
        super().__init__(
            f"currency mismatch: expected {expected}, got {actual}",
            details={"expected": expected, "actual": actual},
        )


class MoneyPrecisionError(MoneyError):
    code = "money_precision"


class UnknownCurrencyError(MoneyError):
    code = "unknown_currency"

    def __init__(self, currency: str, problem: str) -> None:
        super().__init__(f"currency {currency!r}: {problem}", details={"currency": currency})


# --------------------------------------------------------------------------------------------
# Input
# --------------------------------------------------------------------------------------------


class InputError(LedgerError):
    code = "input_error"


class ParseError(InputError):
    """A source file could not be parsed. ``location`` pinpoints the offending record."""

    code = "parse_error"

    def __init__(
        self,
        message: str,
        *,
        source: str,
        line: int | None = None,
        field: str | None = None,
    ) -> None:
        where = source + (f":{line}" if line is not None else "") + (f" [{field}]" if field else "")
        super().__init__(
            f"{where}: {message}", details={"source": source, "line": line, "field": field}
        )
        self.source = source
        self.line = line
        self.field = field


class StatementIntegrityError(InputError):
    """Statement balances do not reconcile with the transactions it lists."""

    code = "statement_integrity"


class EngineInputError(InputError):
    """The engine input violates a structural precondition (duplicate ids, mixed currencies)."""

    code = "engine_input_invalid"


# --------------------------------------------------------------------------------------------
# Integrations
# --------------------------------------------------------------------------------------------


class IntegrationError(LedgerError):
    code = "integration_error"


class IntegrationUnavailable(IntegrationError):
    """A capability is not configured, or (``transient``) cannot be reached right now. Never
    silently replaced by a fallback.

    ``transient`` separates "the database connection dropped / the pool is exhausted", which
    another attempt can clear, from "no database is configured", which it cannot."""

    code = "integration_unavailable"

    def __init__(self, capability: str, reason: str, *, transient: bool = False) -> None:
        super().__init__(
            f"{capability} is unavailable: {reason}",
            details={"capability": capability, "reason": reason}
            | ({"transient": True} if transient else {}),
        )
        self.capability = capability
        self.reason = reason
        self.transient = transient


class ProviderError(IntegrationError):
    """A provider returned an error or an unusable response."""

    code = "provider_error"

    def __init__(
        self,
        provider: str,
        message: str,
        *,
        status: int | None = None,
        provider_code: str | None = None,
        retryable: bool = False,
        request_id: str | None = None,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(
            f"{provider}: {message}",
            details={
                "provider": provider,
                "status": status,
                "provider_code": provider_code,
                "retryable": retryable,
                "request_id": request_id,
            },
        )
        self.provider = provider
        self.status = status
        self.provider_code = provider_code
        self.retryable = retryable
        self.request_id = request_id
        # Set when ledger itself refuses the work for now (a local rate limit) rather than the
        # provider failing: the HTTP layer answers 503 with this Retry-After.
        self.retry_after_seconds = retry_after_seconds


class ReauthorizationRequired(ProviderError):
    """Stored credentials were rejected; a human must reconnect the provider."""

    code = "reauthorization_required"


class WebhookVerificationError(IntegrationError):
    code = "webhook_verification_failed"


class ExtractionRefused(IntegrationError):
    """A document or text extractor declined or produced output that failed validation."""

    code = "extraction_refused"


# --------------------------------------------------------------------------------------------
# Service / workflow
# --------------------------------------------------------------------------------------------


class AuthenticationError(LedgerError):
    code = "authentication_failed"


class PermissionDenied(LedgerError):
    code = "permission_denied"


class NotFound(LedgerError):
    code = "not_found"


class ConflictError(LedgerError):
    """Optimistic-concurrency or state-machine conflict. The client should re-read and retry."""

    code = "conflict"


class TransientStoreError(ConflictError):
    """The database aborted the transaction for reasons of concurrency or load (serialisation
    failure, deadlock, lock or statement timeout): nothing was written and the same operation
    can simply be run again. Distinct from a ``ConflictError`` raised by a constraint, which a
    retry would hit again."""

    code = "conflict_retry"


# PostgreSQL SQLSTATEs of failures another attempt can clear: classes (first two characters)
# and single states. The store translates these into ``TransientStoreError`` or a transient
# ``IntegrationUnavailable("database")``; the job runner retries them.
TRANSIENT_SQLSTATE_CLASSES: Final = frozenset(
    {
        "08",  # connection exception
        "40",  # transaction rollback: serialization_failure, deadlock_detected
        "53",  # insufficient resources: too_many_connections, out_of_memory
        "57",  # operator intervention: query_canceled (statement_timeout), admin_shutdown
        "58",  # system error (I/O error)
    }
)
TRANSIENT_SQLSTATES: Final = frozenset({"55P03"})  # lock_not_available (lock_timeout)


def is_transient_sqlstate(state: str | None) -> bool:
    """True for a SQLSTATE another attempt can clear; ``None`` (a client-side failure such as
    a lost connection) counts as transient."""
    return state is None or state[:2] in TRANSIENT_SQLSTATE_CLASSES or state in TRANSIENT_SQLSTATES


class StaleProposalError(ConflictError):
    """A proposal's inputs changed since it was computed; it must be recomputed, not approved."""

    code = "stale_proposal"


class FencingError(ConflictError):
    """A worker lost its job lease; its writes are rejected."""

    code = "fencing_token_stale"


# --------------------------------------------------------------------------------------------
# Defects (bugs)
# --------------------------------------------------------------------------------------------


class DefectError(LedgerError):
    code = "defect"


class ValidationDefect(DefectError):
    """The independent validator rejected engine output. The run fails; nothing is proposed."""

    code = "validation_defect"

    def __init__(self, failures: Sequence[Mapping[str, Any]]) -> None:
        first = failures[0] if failures else {}
        super().__init__(
            f"{len(failures)} proposal(s) failed independent validation; first: {dict(first)}",
            details={"failures": [dict(f) for f in failures]},
        )
        self.failures = tuple(dict(f) for f in failures)


class ChainIntegrityError(DefectError):
    """The audit hash chain does not verify."""

    code = "chain_integrity"


class SolverModelError(DefectError):
    """A solver model could not be built safely (e.g. objective coefficients overflow)."""

    code = "solver_model"
