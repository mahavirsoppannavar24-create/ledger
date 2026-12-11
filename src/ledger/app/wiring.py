"""Builds the application container from settings.

This is the only place where implementations are chosen. Each implementation is imported
lazily by its fixed factory name, so the application layer depends on contracts only and an
optional integration's dependencies are never imported unless it is configured.

Rules:

* settings ``Unavailable``  -> the capability is ``Unavailable`` with the same reason;
* settings present but the factory cannot be imported or fails -> ``ConfigurationError`` at
  start-up (a broken deployment must not start and then fail on first use);
* nothing is ever substituted for a missing implementation.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Mapping
from types import ModuleType
from typing import Any, Final, cast

import httpx

from ledger.app.container import AppContainer, ProfileLoaders, SystemClock
from ledger.config.ruleset import parse_ruleset
from ledger.config.settings import Settings, Unavailable
from ledger.contracts.ingest import StatementParser
from ledger.contracts.providers import (
    InvoiceExtractor,
    PlaidGateway,
    QboGateway,
    RemittanceInterpreter,
)
from ledger.contracts.store import Clock, Store
from ledger.engine.registry import StageFactory
from ledger.errors import ConfigurationError, LedgerError

# The factory names the application wires, one per stage or adapter. Fixed: configuration
# chooses between registered implementations, never an arbitrary import path.
FACTORIES: Final[Mapping[str, str]] = {
    "store": "ledger.store.postgres:build_store",
    "plaid": "ledger.integrations.plaid:build_plaid_gateway",
    "qbo": "ledger.integrations.qbo:build_qbo_gateway",
    "invoice_extractor": "ledger.documents.azure:build_invoice_extractor",
    "remittance_interpreter": "ledger.documents.remittance:build_remittance_interpreter",
    "statement_parser": "ledger.ingest:build_statement_parser",
    "bank_profile": "ledger.ingest.profiles:load_bank_profile",
    "items_profile": "ledger.ingest.profiles:load_items_profile",
}

Importer = Callable[[str], ModuleType]


def resolve(name: str, importer: Importer = importlib.import_module) -> Callable[..., Any]:
    """Import the factory registered under ``name``; ConfigurationError if it is missing."""
    spec = FACTORIES[name]
    module_name, _, attribute = spec.partition(":")
    try:
        module = importer(module_name)
    except ImportError as exc:
        raise ConfigurationError(
            f"factory {spec}", f"module {module_name!r} is not importable: {exc}"
        ) from exc
    factory = getattr(module, attribute, None)
    if not callable(factory):
        raise ConfigurationError(f"factory {spec}", "attribute is missing or not callable")
    return cast(Callable[..., Any], factory)


def _construct(name: str, build: Callable[[], Any]) -> Any:
    try:
        return build()
    except LedgerError:
        raise
    except Exception as exc:
        raise ConfigurationError(
            f"factory {FACTORIES[name]}", f"construction failed: {exc.__class__.__name__}: {exc}"
        ) from exc


def build_container(
    settings: Settings,
    *,
    clock: Clock | None = None,
    transport: httpx.BaseTransport | None = None,
    engine_overrides: Mapping[str, StageFactory] | None = None,
    importer: Importer = importlib.import_module,
) -> AppContainer:
    """Construct every configured capability. ``transport`` is passed to the HTTP-based
    adapters and kept for the service's own outbound calls (OIDC); None means the network."""
    clk: Clock = clock or SystemClock()

    store: Store | Unavailable
    if isinstance(settings.database, Unavailable):
        store = settings.database
    else:
        build_store = resolve("store", importer)
        db = settings.database
        store = _construct(
            "store", lambda: build_store(db, clock=clk, token_keys=settings.token_keys)
        )

    plaid: PlaidGateway | Unavailable
    if isinstance(settings.plaid, Unavailable):
        plaid = settings.plaid
    else:
        build_plaid = resolve("plaid", importer)
        plaid_settings = settings.plaid
        plaid = _construct(
            "plaid", lambda: build_plaid(plaid_settings, transport=transport, clock=clk)
        )

    qbo: QboGateway | Unavailable
    if isinstance(settings.qbo, Unavailable):
        qbo = settings.qbo
    else:
        build_qbo = resolve("qbo", importer)
        qbo_settings = settings.qbo
        qbo = _construct("qbo", lambda: build_qbo(qbo_settings, transport=transport, clock=clk))

    extractor: InvoiceExtractor | Unavailable
    if isinstance(settings.azure_di, Unavailable):
        extractor = settings.azure_di
    else:
        build_extractor = resolve("invoice_extractor", importer)
        azure_settings = settings.azure_di
        extractor = _construct(
            "invoice_extractor", lambda: build_extractor(azure_settings, transport=transport)
        )

    interpreter: RemittanceInterpreter | Unavailable
    if isinstance(settings.anthropic, Unavailable):
        interpreter = settings.anthropic
    else:
        build_interpreter = resolve("remittance_interpreter", importer)
        anthropic_settings = settings.anthropic
        interpreter = _construct(
            "remittance_interpreter", lambda: build_interpreter(anthropic_settings)
        )

    # File import needs no external service: it is always wired, and a missing parser module
    # is a broken installation, not an unconfigured capability.
    build_parser = resolve("statement_parser", importer)
    parser: StatementParser = _construct("statement_parser", build_parser)
    profiles = ProfileLoaders(
        load_bank_profile=resolve("bank_profile", importer),
        load_items_profile=resolve("items_profile", importer),
    )

    default_ruleset: str | None = None
    if settings.ruleset_path is not None:
        try:
            default_ruleset = settings.ruleset_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigurationError("LEDGER_RULESET_PATH", f"cannot read: {exc}") from exc
        parse_ruleset(default_ruleset, source=str(settings.ruleset_path))  # fail fast

    return AppContainer(
        settings=settings,
        clock=clk,
        store=store,
        statement_parser=parser,
        profiles=profiles,
        plaid=plaid,
        qbo=qbo,
        invoice_extractor=extractor,
        remittance_interpreter=interpreter,
        default_ruleset_source=default_ruleset,
        engine_overrides=engine_overrides,
        http_transport=transport,
    )
