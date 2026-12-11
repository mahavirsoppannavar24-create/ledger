"""The application container: every collaborator a use case may need, resolved once.

A capability that is not configured is held as ``Unavailable(reason)`` and the ``require_*``
accessors turn it into ``IntegrationUnavailable`` (HTTP 503) at the point of use. There is no
fallback object anywhere: an unconfigured Plaid is not an empty Plaid.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

from ledger.config.settings import Capability, QboSettings, Settings, Unavailable
from ledger.contracts.ingest import BankCsvProfile, ItemsCsvProfile, StatementParser
from ledger.contracts.providers import (
    InvoiceExtractor,
    PlaidGateway,
    QboGateway,
    RemittanceInterpreter,
)
from ledger.contracts.store import Clock, Store
from ledger.engine.registry import StageFactory
from ledger.errors import IntegrationUnavailable


class SystemClock:
    """Wall-clock time in UTC (implements ``ledger.contracts.store.Clock``)."""

    def now(self) -> datetime:
        return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class ProfileLoaders:
    """CSV mapping-profile loaders (``ledger.ingest.profiles``)."""

    load_bank_profile: Callable[[Path], BankCsvProfile]
    load_items_profile: Callable[[Path], ItemsCsvProfile]


@dataclass(frozen=True, slots=True)
class AppContainer:
    settings: Settings
    clock: Clock
    store: Store | Unavailable
    statement_parser: StatementParser | Unavailable
    profiles: ProfileLoaders | Unavailable
    plaid: PlaidGateway | Unavailable
    qbo: QboGateway | Unavailable
    invoice_extractor: InvoiceExtractor | Unavailable
    remittance_interpreter: RemittanceInterpreter | Unavailable
    # TOML text of LEDGER_RULESET_PATH (validated at start-up); registered and activated for
    # every workspace created through the API.
    default_ruleset_source: str | None = None
    # Engine stage factory overrides (alternative stage implementations); None = registry
    # defaults.
    engine_overrides: Mapping[str, StageFactory] | None = None
    # Transport for outbound HTTP made by the service itself (OIDC discovery and JWKS).
    # None = the network.
    http_transport: httpx.BaseTransport | None = None

    # -- accessors ----------------------------------------------------------------------------

    def require_store(self) -> Store:
        if isinstance(self.store, Unavailable):
            raise IntegrationUnavailable("database", self.store.reason)
        return self.store

    def require_statement_parser(self) -> StatementParser:
        if isinstance(self.statement_parser, Unavailable):
            raise IntegrationUnavailable("statement_import", self.statement_parser.reason)
        return self.statement_parser

    def require_profiles(self) -> tuple[ProfileLoaders, Path]:
        if isinstance(self.profiles, Unavailable):
            raise IntegrationUnavailable("csv_profiles", self.profiles.reason)
        if self.settings.profile_dir is None:
            raise IntegrationUnavailable("csv_profiles", "not configured: set LEDGER_PROFILE_DIR")
        return self.profiles, self.settings.profile_dir

    def require_plaid(self) -> PlaidGateway:
        if isinstance(self.plaid, Unavailable):
            raise IntegrationUnavailable("plaid", self.plaid.reason)
        return self.plaid

    def require_qbo(self) -> QboGateway:
        if isinstance(self.qbo, Unavailable):
            raise IntegrationUnavailable("qbo", self.qbo.reason)
        return self.qbo

    def require_qbo_writeback(self) -> QboGateway:
        gateway = self.require_qbo()
        qbo = self.settings.qbo
        if not isinstance(qbo, QboSettings) or not qbo.writeback_enabled:
            raise IntegrationUnavailable(
                "qbo_writeback", "LEDGER_QBO_WRITEBACK_ENABLED is not 'true'"
            )
        return gateway

    def require_invoice_extractor(self) -> InvoiceExtractor:
        if isinstance(self.invoice_extractor, Unavailable):
            raise IntegrationUnavailable(
                "azure_document_intelligence", self.invoice_extractor.reason
            )
        return self.invoice_extractor

    def require_remittance_interpreter(self) -> RemittanceInterpreter:
        if isinstance(self.remittance_interpreter, Unavailable):
            raise IntegrationUnavailable("anthropic_remittance", self.remittance_interpreter.reason)
        return self.remittance_interpreter

    def require_credential_storage(self) -> None:
        if not self.settings.token_keys:
            raise IntegrationUnavailable(
                "credential_storage", "not configured: set LEDGER_TOKEN_KEYS"
            )

    # -- reporting ----------------------------------------------------------------------------

    def capabilities(self) -> tuple[Capability, ...]:
        """What this process can do, from the objects actually constructed (not only from the
        settings), so a capability is reported available only if its implementation exists."""

        def cap(name: str, value: object) -> Capability:
            if isinstance(value, Unavailable):
                return Capability(name, False, value.reason)
            return Capability(name, True)

        by_name = {c.name: c for c in self.settings.capabilities()}
        caps = [
            cap("database", self.store),
            by_name["oidc"],
            cap("plaid", self.plaid),
            cap("qbo", self.qbo),
        ]
        writeback = by_name["qbo_writeback"]
        if writeback.available and isinstance(self.qbo, Unavailable):
            writeback = Capability("qbo_writeback", False, self.qbo.reason)
        caps += [
            writeback,
            cap("azure_document_intelligence", self.invoice_extractor),
            cap("anthropic_remittance", self.remittance_interpreter),
            by_name["credential_storage"],
            cap("statement_import", self.statement_parser),
        ]
        if isinstance(self.profiles, Unavailable):
            caps.append(Capability("csv_profiles", False, self.profiles.reason))
        elif self.settings.profile_dir is None:
            caps.append(Capability("csv_profiles", False, "not configured: set LEDGER_PROFILE_DIR"))
        else:
            caps.append(Capability("csv_profiles", True))
        return tuple(caps)
