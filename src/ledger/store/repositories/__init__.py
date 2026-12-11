"""PostgreSQL repositories, one module per protocol of ``ledger.contracts.store``.

Repositories are constructed per unit of work around a ``StoreContext`` (one transaction) and
never commit; ``ledger.store.postgres`` owns transaction boundaries.
"""

from ledger.store.repositories._base import StoreContext, translate_error
from ledger.store.repositories.connections import (
    PostgresConnectionRepository,
    PostgresCredentialHandle,
)
from ledger.store.repositories.documents import PostgresDocumentRepository
from ledger.store.repositories.events import PostgresEventRepository
from ledger.store.repositories.exports import PostgresExportRepository
from ledger.store.repositories.jobs import PostgresJobRepository, backoff_seconds
from ledger.store.repositories.reviews import PostgresReviewRepository
from ledger.store.repositories.rulesets import PostgresRulesetRepository
from ledger.store.repositories.runs import PostgresRunRepository
from ledger.store.repositories.sources import PostgresSourceRepository

__all__ = [
    "PostgresConnectionRepository",
    "PostgresCredentialHandle",
    "PostgresDocumentRepository",
    "PostgresEventRepository",
    "PostgresExportRepository",
    "PostgresJobRepository",
    "PostgresReviewRepository",
    "PostgresRulesetRepository",
    "PostgresRunRepository",
    "PostgresSourceRepository",
    "StoreContext",
    "backoff_seconds",
    "translate_error",
]
